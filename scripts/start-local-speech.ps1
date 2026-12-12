param(
    [Parameter(Mandatory=$true)][string]$Manifest,
    [Parameter(Mandatory=$true)][string]$SessionId,
    [string]$ReferenceAudio = '',
    [switch]$CheckOnly,
    [switch]$PlanOnly,
    [switch]$RefreshPerformance
)
$ErrorActionPreference = 'Stop'
if ($SessionId -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]*$') { throw 'Invalid session ID.' }
if ($CheckOnly -and $PlanOnly) { throw 'Choose CheckOnly or PlanOnly.' }
$repo = Split-Path $PSScriptRoot -Parent
$envFile = Join-Path $repo '.env'
if (Test-Path -LiteralPath $envFile) {
    foreach ($line in [IO.File]::ReadAllLines($envFile)) {
        $clean = $line.Trim()
        if (-not $clean -or $clean.StartsWith('#')) { continue }
        if ($clean -notmatch '^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') { throw 'Unsupported .env syntax.' }
        $key, $value = $Matches[1], $Matches[2].Trim()
        if ($value.Length -ge 2 -and (($value.StartsWith('"') -and $value.EndsWith('"')) -or
            ($value.StartsWith("'") -and $value.EndsWith("'")))) { $value = $value.Substring(1,$value.Length-2) }
        [Environment]::SetEnvironmentVariable($key,$value,'Process')
    }
}
function Set-DefaultEnv([string]$Name,[string]$Value) {
    if (-not [Environment]::GetEnvironmentVariable($Name,'Process')) {
        [Environment]::SetEnvironmentVariable($Name,$Value,'Process')
    }
}
$workerBase = $env:MANIMIND_WORKER_MODEL_BASE_URL
if (-not $workerBase) { $workerBase = $env:MANIMIND_MODEL_BASE_URL }
if ($env:MANIMIND_MODEL_BASE_URL -and $workerBase -and
    $workerBase.TrimEnd('/') -eq $env:MANIMIND_MODEL_BASE_URL.TrimEnd('/') -and
    (-not $env:MANIMIND_WORKER_MODEL_PROVIDER -or $env:MANIMIND_WORKER_MODEL_PROVIDER -eq $env:MANIMIND_MODEL_PROVIDER)) {
    Set-DefaultEnv 'MANIMIND_WORKER_API_KEY' $env:OPENAI_API_KEY
}
$cache = Join-Path $repo 'runtime/cache/local-speech'
Set-DefaultEnv 'MANIMIND_LOCAL_SPEECH_PYTHON' (Join-Path $cache 'venv/Scripts/python.exe')
Set-DefaultEnv 'MANIMIND_LOCAL_TTS_MODEL_DIR' (Join-Path $cache 'tts')
Set-DefaultEnv 'MANIMIND_LOCAL_ASR_MODEL_DIR' (Join-Path $cache 'asr')
Set-DefaultEnv 'MANIMIND_PERFORMANCE_PROFILE' (Join-Path $repo 'runtime/performance-profile.json')
if ($ReferenceAudio) { $env:MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO = [IO.Path]::GetFullPath($ReferenceAudio) }
if ($CheckOnly -and (-not $env:MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO -or
    -not (Test-Path -LiteralPath $env:MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO -PathType Leaf))) {
    throw 'Supply -ReferenceAudio or MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO with an existing voice WAV.'
}
$env:MANIMIND_TTS_PROVIDER = 'vibevoice'
Set-DefaultEnv 'MANIMIND_AUDIO_TRANSCRIPT_COMMAND' (ConvertTo-Json -Compress -InputObject @(
    $env:MANIMIND_LOCAL_SPEECH_PYTHON,'-m','manimind.local_speech','asr','--model',
    $env:MANIMIND_LOCAL_ASR_MODEL_DIR,'--audio','{audio}','--output','{output}'))
Set-DefaultEnv 'MANIMIND_PROJECT_ROOT' $repo
Set-DefaultEnv 'MANIMIND_PYTHON_PATH' (Join-Path $env:LOCALAPPDATA 'Programs/Python/Python312/python.exe')
Set-DefaultEnv 'MANIMIND_FFMPEG_PATH' 'D:/ffmpeg/bin/ffmpeg.exe'
Set-DefaultEnv 'MANIMIND_MANIM_PATH' (Join-Path $repo 'runtime/cache/manimce/venv/Scripts/manim.exe')
Set-DefaultEnv 'MANIMIND_MANIM_BACKEND' 'manimce'
Set-DefaultEnv 'MANIMIND_CHROME_PATH' 'C:/Program Files/Google/Chrome/Application/chrome.exe'
$node = Get-Command node.exe -ErrorAction SilentlyContinue
if ($node) { Set-DefaultEnv 'MANIMIND_NODE_PATH' $node.Source }
$reviewBase = $env:MANIMIND_REVIEW_MODEL_BASE_URL
if (-not $reviewBase) { $reviewBase = $env:MANIMIND_MODEL_BASE_URL }
$reviewModel = $env:MANIMIND_REVIEW_MODEL
if (-not $reviewModel) { $reviewModel = $env:MANIMIND_MODEL }
if (-not (Test-Path Env:MANIMIND_REVIEW_SUPPORTS_IMAGES) -and $reviewBase -and
    ([Uri]$reviewBase).Host -eq 'api.deepseek.com' -and $reviewModel -eq 'deepseek-flash') {
    $env:MANIMIND_REVIEW_SUPPORTS_IMAGES = '1'
}
$env:PATH = @((Split-Path $env:MANIMIND_PYTHON_PATH),(Split-Path $env:MANIMIND_MANIM_PATH),
    (Split-Path $env:MANIMIND_FFMPEG_PATH),'D:/MiKTeX/miktex/bin/x64',$env:PATH) -join ';'
# Preserve the main process dependencies; heavy speech packages stay isolated.
$env:PYTHONPATH = @((Join-Path $repo 'src'),(Join-Path $repo 'runtime/cache/console-deps'),$env:PYTHONPATH) -join ';'
$env:PYTHONUTF8='1'; $env:PYTHONIOENCODING='utf-8'
Push-Location $repo
try {
    if ($RefreshPerformance) {
        $prepareArguments = @('-m','manimind.local_speech','prepare','--model',
            $env:MANIMIND_LOCAL_TTS_MODEL_DIR,'--output',$env:MANIMIND_PERFORMANCE_PROFILE)
        if ($RefreshPerformance) { $prepareArguments += '--refresh' }
        & $env:MANIMIND_LOCAL_SPEECH_PYTHON @prepareArguments
        if ($LASTEXITCODE -ne 0) { throw 'Performance preparation failed; production was not started.' }
    }
    # Browsing the workbench must not import speech libraries or hash model
    # weights. Speech preparation checks them before spoken-reading requests.
    if ($CheckOnly) {
        & $env:MANIMIND_PYTHON_PATH -c 'from manimind.tts import validate_local_speech; validate_local_speech()'
        if ($LASTEXITCODE -ne 0) { throw 'Run scripts/setup-local-speech.ps1 first; production was not started.' }
        Write-Output 'Local complete-take speech and ASR offline checks passed; no model inference.'
    }
    if ($CheckOnly) { return }
    if ($PlanOnly) {
        & $env:MANIMIND_PYTHON_PATH -m manimind.main work-plan $Manifest --all
    } else {
        & $env:MANIMIND_PYTHON_PATH -m manimind.main console $Manifest --session-id $SessionId
    }
    if ($LASTEXITCODE -ne 0) { throw 'The local production command stopped with an error.' }
} finally { Pop-Location }
