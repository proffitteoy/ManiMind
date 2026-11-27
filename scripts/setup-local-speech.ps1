param(
    [string]$Python = 'python',
    [string]$CacheDir = '',
    [switch]$SkipDownload
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
if (-not $CacheDir) { $CacheDir = Join-Path $repo 'runtime/cache/local-speech' }
$CacheDir = [IO.Path]::GetFullPath($CacheDir)
New-Item -ItemType Directory -Path $CacheDir -Force | Out-Null
$localPython = Join-Path $CacheDir 'venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $localPython)) {
    & $Python -m venv (Join-Path $CacheDir 'venv')
    if ($LASTEXITCODE -ne 0) { throw 'Cannot create isolated local speech environment.' }
}
& $localPython -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.15.0
if ($LASTEXITCODE -ne 0) { throw 'CPU PyTorch installation failed.' }
$dependencyCode = "import sys,tomllib; print('\n'.join(tomllib.load(open(sys.argv[1],'rb'))['project']['optional-dependencies']['speech-longform']))"
$deps = @(& $localPython -c $dependencyCode (Join-Path $repo 'pyproject.toml'))
if ($LASTEXITCODE -ne 0) { throw 'Cannot read local speech dependencies.' }
& $localPython -m pip install @deps
if ($LASTEXITCODE -ne 0) { throw 'Local speech dependency installation failed.' }
$env:PYTHONPATH = (Join-Path $repo 'src') + ';' + $env:PYTHONPATH
$env:HF_HOME = Join-Path $CacheDir 'hf-cache'
$env:PYTHONIOENCODING = 'utf-8'
# Use ordinary resumable HTTPS. Respect an existing proxy, or the user's
# enabled Windows proxy, only in this process; never change system settings.
if (-not $env:HF_HUB_DISABLE_XET) { $env:HF_HUB_DISABLE_XET = '1' }
$env:HF_HUB_DISABLE_IMPLICIT_TOKEN = '1'
if (-not $env:HTTPS_PROXY) {
    $settings = Get-ItemProperty -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction SilentlyContinue
    if ($settings.ProxyEnable -eq 1 -and $settings.ProxyServer -match '^[A-Za-z0-9.:-]+:\d+$') {
        $env:HTTPS_PROXY = 'http://' + $settings.ProxyServer
        if (-not $env:HTTP_PROXY) { $env:HTTP_PROXY = $env:HTTPS_PROXY }
    }
}
if (-not $SkipDownload) {
    & $localPython -m manimind.local_speech install --cache $CacheDir
    if ($LASTEXITCODE -ne 0) { throw 'Pinned local model download failed; rerun this setup to resume.' }
}
& $localPython -m manimind.local_speech check --tts (Join-Path $CacheDir 'tts') --asr (Join-Path $CacheDir 'asr')
if ($LASTEXITCODE -ne 0) { throw 'Offline local speech check failed.' }
Write-Output 'Local speech environment ready. No model inference, API call or production was run.'
