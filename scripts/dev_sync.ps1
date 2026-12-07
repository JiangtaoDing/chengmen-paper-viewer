<#
.SYNOPSIS
  Sync development repository -> local installed Antigravity plugin directory cleanly.

.DESCRIPTION
  Copies all managed runtime files (excluding .git, dist, tests, node_modules, __pycache__)
  from this git repository to ~/.gemini/config/plugins/chengmen-paper-viewer, so you always
  develop in one source-of-truth git repo while testing live inside Antigravity.
#>
[CmdletBinding()]
param(
    [string]$TargetDir = "",
    [switch]$LockDev
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $TargetDir) {
    $TargetDir = Join-Path $HOME ".gemini\config\plugins\chengmen-paper-viewer"
}

$TopFiles = @(
    "plugin.json", "mcp_config.json", "hooks.json",
    "mcp_server.py", "paper_viewer.py", "paper_lock.py",
    "paper_collab.py", "venue_refs.py", "paper_updater.py",
    "requirements.txt", "start_viewer.ps1", "zh_template.json",
    "README.md", "LICENSE", "install.ps1", "install.sh"
)
$Dirs = @("assets", "rules", "skills", "skill", "sidecars", "mcp_app\dist", "collab_server", "scripts")

New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null

$count = 0
foreach ($f in $TopFiles) {
    $src = Join-Path $RepoRoot $f
    if (Test-Path -LiteralPath $src) {
        Copy-Item -LiteralPath $src -Destination (Join-Path $TargetDir $f) -Force
        $count++
    }
}

foreach ($d in $Dirs) {
    $srcDir = Join-Path $RepoRoot $d
    if (-not (Test-Path -LiteralPath $srcDir)) { continue }
    Get-ChildItem -LiteralPath $srcDir -Recurse -File | Where-Object {
        $_.FullName -notmatch "\\(\.git|__pycache__|\.pytest_cache|node_modules)\\" -and
        $_.Extension -notin @(".pyc", ".pyo")
    } | ForEach-Object {
        $rel = $_.FullName.Substring($RepoRoot.Length + 1)
        $dst = Join-Path $TargetDir $rel
        $parent = Split-Path $dst -Parent
        if (-not (Test-Path -LiteralPath $parent)) {
            New-Item -ItemType Directory -Path $parent -Force | Out-Null
        }
        Copy-Item -LiteralPath $_.FullName -Destination $dst -Force
        $count++
    }
}

if ($LockDev) {
    Set-Content -LiteralPath (Join-Path $TargetDir ".chengmen_dev_lock") -Value "local-dev-sync" -Encoding UTF8
}

Write-Host "Synced $count files from $RepoRoot -> $TargetDir" -ForegroundColor Green
