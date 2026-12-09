<#
.SYNOPSIS
  Chengmen Paper Viewer - One-Click Windows Release Installer & Upgrader.

.DESCRIPTION
  Downloads the latest verified Release archive from GitHub Releases (with
  optional mirror acceleration), strictly verifies SHA-256 against manifest.json,
  installs PyMuPDF if missing, backs up any previous installation with full
  rollback metadata, cleans stale managed files, and installs the plugin into
  ~/.gemini/config/plugins/chengmen-paper-viewer.

.EXAMPLE
  irm https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/latest/download/install.ps1 | iex

.EXAMPLE
  .\install.ps1 -Mirror "https://ghfast.top/"
#>
[CmdletBinding()]
param(
    [string]$Version = "",
    [ValidateSet("stable", "beta")]
    [string]$Channel = "stable",
    [string]$Mirror = "",
    [string]$InstallDir = "",
    [string]$Repo = "JiangtaoDing/chengmen-paper-viewer",
    [switch]$SkipPip
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

if (-not $InstallDir) {
    $InstallDir = Join-Path $HOME ".gemini\config\plugins\chengmen-paper-viewer"
}
$DataDir = Join-Path $HOME ".gemini\antigravity\plugin_data\chengmen-paper-viewer"
if (-not (Test-Path (Split-Path $DataDir -Parent))) {
    $DataDir = Join-Path $HOME ".chengmen_paper_viewer"
}

$DefaultMirrors = @("https://ghfast.top/", "https://gh-proxy.com/")

function Resolve-CandidateUrls([string]$TargetUrl, [string]$CustomMirror) {
    $list = New-Object System.Collections.Generic.List[string]
    if ($CustomMirror) {
        $m = $CustomMirror.Trim()
        if (-not $m.StartsWith("https://")) { throw "Mirror URL must start with https://" }
        $list.Add(($m.TrimEnd("/") + "/" + $TargetUrl))
    }
    $list.Add($TargetUrl)
    foreach ($fb in $DefaultMirrors) {
        $cand = $fb.TrimEnd("/") + "/" + $TargetUrl
        if (-not $list.Contains($cand)) { $list.Add($cand) }
    }
    return $list
}

function Download-FirstOk([string[]]$Urls, [string]$OutFile, [int]$TimeoutSec = 30) {
    $lastErr = $null
    foreach ($u in $Urls) {
        try {
            Write-Host "  -> $u" -ForegroundColor DarkGray
            Invoke-WebRequest -Uri $u -OutFile $OutFile -TimeoutSec $TimeoutSec -UseBasicParsing -Headers @{ "User-Agent" = "chengmen-installer/1.0" }
            return $u
        } catch {
            $lastErr = $_.Exception.Message
        }
    }
    throw "All download sources failed. Last error: $lastErr"
}

Write-Host ""
Write-Host "=== Chengmen Paper Viewer Installer ===" -ForegroundColor Cyan

# 1. Check Python & PyMuPDF
$PythonCmd = $null
foreach ($cand in @("python", "python3", "py")) {
    $found = Get-Command $cand -ErrorAction SilentlyContinue
    if ($found) {
        try {
            $verOut = & $found.Source -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
            if ($verOut) {
                $parts = $verOut.Trim().Split(".")
                if ([int]$parts[0] -ge 3 -and [int]$parts[1] -ge 9) {
                    $PythonCmd = $found.Source
                    break
                }
            }
        } catch {}
    }
}
if (-not $PythonCmd) {
    throw "Python 3.9+ not found on PATH. Please install Python 3.9+ first."
}
Write-Host "[1/5] Python: $PythonCmd" -ForegroundColor Green

if (-not $SkipPip) {
    & $PythonCmd -c "import pymupdf" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "      Installing required Python dependency (pymupdf)..." -ForegroundColor Yellow
        & $PythonCmd -m pip install --disable-pip-version-check "pymupdf>=1.24.0,<2.0"
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "pip install pymupdf failed; please run: pip install `"pymupdf>=1.24.0,<2.0`""
        }
    }
}

# 2. Fetch manifest.json
if ($Version) {
    $tag = if ($Version.StartsWith("v")) { $Version } else { "v$Version" }
    $ManifestUrl = "https://github.com/$Repo/releases/download/$tag/manifest.json"
} elseif ($Channel -eq "beta") {
    $ManifestUrl = "https://github.com/$Repo/releases/download/beta/manifest.json"
} else {
    $ManifestUrl = "https://github.com/$Repo/releases/latest/download/manifest.json"
}

$TmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("chengmen_install_" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Path $TmpRoot -Force | Out-Null

try {
    Write-Host "[2/5] Fetching release manifest..." -ForegroundColor Green
    $ManifestFile = Join-Path $TmpRoot "manifest.json"
    $null = Download-FirstOk -Urls (Resolve-CandidateUrls $ManifestUrl $Mirror) -OutFile $ManifestFile -TimeoutSec 15
    $Manifest = Get-Content -LiteralPath $ManifestFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $Ver = [string]$Manifest.version
    $AssetUrl = [string]$Manifest.asset.url
    $ExpectedSha = ([string]$Manifest.asset.sha256).ToLower()
    if (-not $Ver -or -not $AssetUrl -or $ExpectedSha.Length -ne 64) {
        throw "Invalid manifest.json received."
    }
    Write-Host "      Target Release: v$Ver ($($Manifest.channel))" -ForegroundColor Cyan

    # 3. Download & SHA-256 verify zip
    Write-Host "[3/5] Downloading release archive & verifying SHA-256..." -ForegroundColor Green
    $ZipFile = Join-Path $TmpRoot ("chengmen-paper-viewer-v$Ver.zip")
    $DownloadedUrl = $null
    foreach ($u in (Resolve-CandidateUrls $AssetUrl $Mirror)) {
        try {
            Write-Host "  -> $u" -ForegroundColor DarkGray
            Invoke-WebRequest -Uri $u -OutFile $ZipFile -TimeoutSec 60 -UseBasicParsing -Headers @{ "User-Agent" = "chengmen-installer/1.0" }
            $ActualSha = (Get-FileHash -LiteralPath $ZipFile -Algorithm SHA256).Hash.ToLower()
            if ($ActualSha -eq $ExpectedSha) {
                $DownloadedUrl = $u
                break
            }
            Write-Warning "SHA-256 mismatch from $u (expected $($ExpectedSha.Substring(0,12))..., got $($ActualSha.Substring(0,12))...); trying next source."
            Remove-Item -LiteralPath $ZipFile -Force -ErrorAction SilentlyContinue
        } catch {
            Write-Warning "Download failed from $u : $($_.Exception.Message)"
        }
    }
    if (-not $DownloadedUrl) {
        throw "Failed to download a SHA-256-verified release archive."
    }
    Write-Host "      SHA-256 verified OK ($($ExpectedSha.Substring(0,16))...)" -ForegroundColor Green

    # 4. Guard against overwriting a developer .git worktree
    if ((Test-Path (Join-Path $InstallDir ".git")) -or (Test-Path (Join-Path $InstallDir ".chengmen_dev_lock"))) {
        throw "Refused to overwrite developer git/locked directory at $InstallDir. Use git pull or specify a different -InstallDir."
    }

    $UnpackDir = Join-Path $TmpRoot "unpacked"
    Expand-Archive -LiteralPath $ZipFile -DestinationPath $UnpackDir -Force
    $SrcRoot = $UnpackDir
    if (-not (Test-Path (Join-Path $SrcRoot "plugin.json"))) {
        $subDirs = Get-ChildItem -LiteralPath $UnpackDir -Directory
        if ($subDirs.Count -eq 1 -and (Test-Path (Join-Path $subDirs[0].FullName "plugin.json"))) {
            $SrcRoot = $subDirs[0].FullName
        } else {
            throw "Release archive does not contain plugin.json."
        }
    }

    # Collect new release relative paths
    $NewRelSet = New-Object System.Collections.Generic.HashSet[string]
    Get-ChildItem -LiteralPath $SrcRoot -Recurse -File | ForEach-Object {
        $rel = $_.FullName.Substring($SrcRoot.Length + 1).Replace("\", "/")
        [void]$NewRelSet.Add($rel)
    }

    # Read old managed files (if upgrading an existing Release install)
    $OldManaged = New-Object System.Collections.Generic.List[string]
    $OldVer = ""
    if (Test-Path (Join-Path $InstallDir "plugin.json")) {
        try {
            $oldPj = Get-Content -LiteralPath (Join-Path $InstallDir "plugin.json") -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($oldPj.version) { $OldVer = [string]$oldPj.version }
        } catch {}
    }
    $OldRfPath = Join-Path $InstallDir "release_files.json"
    if (Test-Path -LiteralPath $OldRfPath) {
        try {
            $oldRf = Get-Content -LiteralPath $OldRfPath -Raw -Encoding UTF8 | ConvertFrom-Json
            foreach ($item in $oldRf.files) {
                $p = if ($item.path) { [string]$item.path } else { [string]$item }
                if ($p) { $OldManaged.Add($p.Replace("\", "/")) }
            }
        } catch {}
    }

    Write-Host "[4/5] Installing to $InstallDir ..." -ForegroundColor Green
    if ((Test-Path $InstallDir) -and $OldVer) {
        $BackupId = "v${OldVer}_" + (Get-Date -Format "yyyyMMdd_HHmmss")
        $BackupDir = Join-Path $DataDir ("updates\backups\" + $BackupId)
        $BackupFilesDir = Join-Path $BackupDir "files"
        New-Item -ItemType Directory -Path $BackupFilesDir -Force | Out-Null
        $BackedUp = New-Object System.Collections.Generic.List[string]
        $ToBackup = New-Object System.Collections.Generic.HashSet[string]
        foreach ($r in $NewRelSet) { [void]$ToBackup.Add($r) }
        foreach ($r in $OldManaged) { [void]$ToBackup.Add($r) }
        foreach ($r in $ToBackup) {
            $srcOld = Join-Path $InstallDir ($r.Replace("/", "\"))
            if (Test-Path -LiteralPath $srcOld -PathType Leaf) {
                $dstBk = Join-Path $BackupFilesDir ($r.Replace("/", "\"))
                $bkParent = Split-Path $dstBk -Parent
                if (-not (Test-Path -LiteralPath $bkParent)) { New-Item -ItemType Directory -Path $bkParent -Force | Out-Null }
                Copy-Item -LiteralPath $srcOld -Destination $dstBk -Force
                $BackedUp.Add($r)
            }
        }
        $AddedOnly = New-Object System.Collections.Generic.List[string]
        foreach ($r in $NewRelSet) {
            if (-not $BackedUp.Contains($r)) { $AddedOnly.Add($r) }
        }
        $BackupMeta = @{
            backup_id = $BackupId
            from_version = $OldVer
            to_version = $Ver
            created_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
            backed_up_files = $BackedUp
            added_files = $AddedOnly
        }
        $BackupMeta | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $BackupDir "backup_meta.json") -Encoding UTF8
        Write-Host "      Previous v$OldVer backed up to $BackupDir" -ForegroundColor DarkGray
    } else {
        New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    }

    # Copy all release files cleanly file-by-file (avoids PowerShell 5.1 Copy-Item -Recurse nesting existing folders)
    foreach ($rel in $NewRelSet) {
        $relWin = $rel.Replace("/", "\")
        $srcFile = Join-Path $SrcRoot $relWin
        $dstFile = Join-Path $InstallDir $relWin
        $dstParent = Split-Path $dstFile -Parent
        if (-not (Test-Path -LiteralPath $dstParent)) {
            New-Item -ItemType Directory -Path $dstParent -Force | Out-Null
        }
        Copy-Item -LiteralPath $srcFile -Destination $dstFile -Force
    }

    # Clean stale managed files removed in the new release
    foreach ($r in $OldManaged) {
        if (-not $NewRelSet.Contains($r) -and $r -ne ".chengmen_install.json") {
            $stalePath = Join-Path $InstallDir ($r.Replace("/", "\"))
            if (Test-Path -LiteralPath $stalePath -PathType Leaf) {
                Remove-Item -LiteralPath $stalePath -Force -ErrorAction SilentlyContinue
            }
        }
    }

    # Stamp install metadata for automatic updater
    $StampObj = @{
        source = "release"
        version = $Ver
        channel = [string]$Manifest.channel
        installed_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        asset_sha256 = $ExpectedSha
        downloaded_from = $DownloadedUrl
        requirements_hash = [string]$Manifest.requirements_hash
    }
    $StampObj | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $InstallDir ".chengmen_install.json") -Encoding UTF8

    if ($Mirror) {
        New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
        $UpdStatePath = Join-Path $DataDir "update_state.json"
        if (-not (Test-Path $UpdStatePath)) {
            @{ schema_version = 1; policy = "notify"; channel = $Channel; mirror_url = $Mirror.TrimEnd("/") + "/" } |
                ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $UpdStatePath -Encoding UTF8
        }
    }

    Write-Host "[5/5] Done! Installed Chengmen Paper Viewer v$Ver." -ForegroundColor Green
    Write-Host ""
    Write-Host "  Plugin path : $InstallDir" -ForegroundColor White
    Write-Host "  Auto-update : Enabled (toolbar version badge -> one-click or idle auto-update)" -ForegroundColor White
    Write-Host "  Next step   : Open Antigravity -> UI Plugins -> Chengmen Paper Viewer" -ForegroundColor Cyan
    Write-Host ""
} finally {
    Remove-Item -LiteralPath $TmpRoot -Recurse -Force -ErrorAction SilentlyContinue
}
