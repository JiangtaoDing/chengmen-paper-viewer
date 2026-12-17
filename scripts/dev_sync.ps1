<#
.SYNOPSIS
  Sync development repository -> local installed Antigravity and/or OpenAI Codex plugin directory cleanly.

.DESCRIPTION
  Copies all managed runtime files (excluding .git, dist, tests, node_modules, __pycache__)
  from this git repository to Antigravity (~/.gemini/config/plugins/chengmen-paper-viewer)
  and/or OpenAI Codex (~/.agents/plugins/chengmen-paper-viewer + marketplace.json, plus
  ~/.codex/tools/chengmen-paper-viewer if already present).
#>
[CmdletBinding()]
param(
    [ValidateSet("antigravity", "codex", "all")]
    [string]$Target = "antigravity",
    [string]$TargetDir = "",
    [switch]$LockDev
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

$TopFiles = @(
    "plugin.json", "mcp_config.json", ".mcp.json", "hooks.json",
    "mcp_server.py", "paper_viewer.py", "paper_lock.py",
    "paper_collab.py", "venue_refs.py", "paper_updater.py",
    "requirements.txt", "start_viewer.ps1", "zh_template.json",
    "README.md", "LICENSE", "install.ps1", "install.sh"
)
$Dirs = @(".codex-plugin", "assets", "rules", "skills", "skill", "sidecars", "collab_server", "scripts")
$LegacyDirs = @("mcp_app")

function Write-Utf8NoBom([string]$Path, [string]$Text) {
    $parent = Split-Path $Path -Parent
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Text, $Utf8NoBom)
}

function Resolve-PythonPath {
    foreach ($cand in @("python", "python3", "py")) {
        $found = Get-Command $cand -ErrorAction SilentlyContinue
        if ($found) {
            try {
                & $found.Source -c "import sys; assert sys.version_info >= (3, 9)" 2>$null
                if ($LASTEXITCODE -eq 0) { return $found.Source }
            } catch {}
        }
    }
    return "python"
}

function Sync-TreeTo([string]$DestDir) {
    New-Item -ItemType Directory -Path $DestDir -Force | Out-Null
    $count = 0
    foreach ($f in $TopFiles) {
        $src = Join-Path $RepoRoot $f
        if (Test-Path -LiteralPath $src) {
            Copy-Item -LiteralPath $src -Destination (Join-Path $DestDir $f) -Force
            $count++
        }
    }
    foreach ($d in $Dirs) {
        $srcDir = Join-Path $RepoRoot $d
        if (-not (Test-Path -LiteralPath $srcDir)) { continue }
        Get-ChildItem -LiteralPath $srcDir -Recurse -File -Force | Where-Object {
            $_.FullName -notmatch "\\(\.git|__pycache__|\.pytest_cache|node_modules)\\" -and
            $_.Extension -notin @(".pyc", ".pyo")
        } | ForEach-Object {
            $rel = $_.FullName.Substring($RepoRoot.Length + 1)
            $dst = Join-Path $DestDir $rel
            $parent = Split-Path $dst -Parent
            if (-not (Test-Path -LiteralPath $parent)) {
                New-Item -ItemType Directory -Path $parent -Force | Out-Null
            }
            Copy-Item -LiteralPath $_.FullName -Destination $dst -Force
            $count++
        }
    }
    foreach ($ld in $LegacyDirs) {
        $staleDir = Join-Path $DestDir $ld
        if (Test-Path -LiteralPath $staleDir) {
            Remove-Item -LiteralPath $staleDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if ($LockDev) {
        Write-Utf8NoBom (Join-Path $DestDir ".chengmen_dev_lock") "local-dev-sync`n"
    }
    Write-Host "Synced $count files from $RepoRoot -> $DestDir" -ForegroundColor Green
}

function Configure-CodexPlugin([string]$PluginDir, [string]$DataDir) {
    $PluginDir = [System.IO.Path]::GetFullPath($PluginDir)
    $DataDir = [System.IO.Path]::GetFullPath($DataDir)
    $pyExe = Resolve-PythonPath
    $mcpObj = @{
        mcpServers = @{
            chengmen_viewer = @{
                command = $pyExe
                cwd = $PluginDir.Replace("\", "/")
                args = @(
                    "-B",
                    (Join-Path $PluginDir "mcp_server.py").Replace("\", "/"),
                    "--data-dir",
                    $DataDir.Replace("\", "/"),
                    "--host-mode",
                    "auto"
                )
            }
        }
    }
    Write-Utf8NoBom (Join-Path $PluginDir ".mcp.json") (($mcpObj | ConvertTo-Json -Depth 6) + "`n")

    $mpParent = Split-Path $PluginDir -Parent
    $pluginLeaf = Split-Path $PluginDir -Leaf
    $mpPath = Join-Path $mpParent "marketplace.json"
    $mpObj = $null
    if (Test-Path -LiteralPath $mpPath) {
        try {
            $mpObj = Get-Content -LiteralPath $mpPath -Raw -Encoding UTF8 | ConvertFrom-Json
        } catch {
            $mpObj = $null
        }
    }
    $existingPlugins = New-Object System.Collections.Generic.List[object]
    if ($mpObj -and $mpObj.plugins) {
        foreach ($p in $mpObj.plugins) {
            if ($p -and $p.name -ne "chengmen-paper-viewer") {
                $existingPlugins.Add($p)
            }
        }
    }
    $relSource = "./$pluginLeaf"
    $entry = @{
        name = "chengmen-paper-viewer"
        source = @{
            source = "local"
            path = $relSource
        }
        policy = @{
            installation = "AVAILABLE"
            authentication = "ON_INSTALL"
        }
        category = "Productivity"
    }
    $existingPlugins.Add($entry)
    $finalMp = @{
        name = if ($mpObj -and $mpObj.name) { [string]$mpObj.name } else { "local-plugins" }
        interface = if ($mpObj -and $mpObj.interface) { $mpObj.interface } else { @{ displayName = "Local Plugins" } }
        plugins = @($existingPlugins.ToArray())
    }
    Write-Utf8NoBom $mpPath (($finalMp | ConvertTo-Json -Depth 8) + "`n")
    Write-Host "Registered Codex local plugin in $mpPath" -ForegroundColor Cyan
}

if ($TargetDir) {
    $TargetDir = [System.IO.Path]::GetFullPath($TargetDir)
    Sync-TreeTo $TargetDir
    if ($Target -eq "codex") {
        $codexData = Join-Path $HOME ".chengmen_paper_viewer"
        Configure-CodexPlugin $TargetDir $codexData
    }
    exit 0
}

if ($Target -eq "antigravity" -or $Target -eq "all") {
    $agyDir = Join-Path $HOME ".gemini\config\plugins\chengmen-paper-viewer"
    Sync-TreeTo $agyDir
}

if ($Target -eq "codex" -or $Target -eq "all") {
    $codexDir = Join-Path $HOME ".agents\plugins\chengmen-paper-viewer"
    $codexData = Join-Path $HOME ".chengmen_paper_viewer"
    Sync-TreeTo $codexDir
    Configure-CodexPlugin $codexDir $codexData

    # Also refresh legacy ~/.codex/tools/chengmen-paper-viewer if already present and not a git repo
    $legacyCodexTool = Join-Path $HOME ".codex\tools\chengmen-paper-viewer"
    if ((Test-Path -LiteralPath $legacyCodexTool) -and -not (Test-Path -LiteralPath (Join-Path $legacyCodexTool ".git"))) {
        Sync-TreeTo $legacyCodexTool
    }
}
