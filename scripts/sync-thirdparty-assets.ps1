<#
.SYNOPSIS
同步显式指定的 Manim skill，并核对固定 HTML 卡片墙资源。

.DESCRIPTION
HTML 模板和字体由 SOURCE.json 固定，不接受批量同步。
#>

[CmdletBinding()]
param(
    [string]$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
    [string]$HtmlSkillSource = "",
    [string]$ManimSkillSource = "",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

if (-not [string]::IsNullOrWhiteSpace($HtmlSkillSource)) {
    throw "HTML style is pinned. Update resources/skills/html-animation/SOURCE.json manually; bulk HTML sync is disabled."
}

$htmlTarget = Join-Path $Root "resources\skills\html-animation"
$manimSkillTarget = Join-Path $Root "resources\skills\manim\SKILL.md"
$manimCopied = $false
if (-not [string]::IsNullOrWhiteSpace($ManimSkillSource)) {
    if (-not (Test-Path -LiteralPath $ManimSkillSource -PathType Leaf)) {
        throw "manim_skill_source_not_found: $ManimSkillSource"
    }
    if (-not $DryRun) {
        New-Item -ItemType Directory -Path (Split-Path -Parent $manimSkillTarget) -Force | Out-Null
        Copy-Item -LiteralPath $ManimSkillSource -Destination $manimSkillTarget -Force
        $manimCopied = $true
    }
}

$report = [ordered]@{
    root = $Root
    dry_run = [bool]$DryRun
    html_skill = [ordered]@{
        source = "resources/skills/html-animation/SOURCE.json"
        target = $htmlTarget
        pinned = $true
        copied = @()
        skill_exists = (Test-Path -LiteralPath (Join-Path $htmlTarget "SKILL.md"))
        template_exists = (Test-Path -LiteralPath (Join-Path $htmlTarget "assets/template.html"))
    }
    manim_skill = [ordered]@{
        source = $ManimSkillSource
        target = $manimSkillTarget
        copied = $manimCopied
    }
    # 固定生产 skill 的升级按 SOURCE.json 手工白名单核对。
    frozen_production_skills = [ordered]@{
        card_wall_source = "resources/skills/html-animation/SOURCE.json"
        card_wall_style = "ai-animation-card-wall-v1"
    }
    timestamp = (Get-Date).ToString("s")
}

$reportPath = Join-Path $Root "runtime\thirdparty-sync-report.json"
if (-not $DryRun) {
    New-Item -ItemType Directory -Path (Split-Path -Parent $reportPath) -Force | Out-Null
    $report | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $reportPath -Encoding UTF8
}

Write-Host "Third-party asset sync finished."
Write-Host "HTML style: pinned card wall (not modified)"
Write-Host ("Manim skill copied: " + $manimCopied)
if (-not $DryRun) {
    Write-Host ("Report: " + $reportPath)
}
