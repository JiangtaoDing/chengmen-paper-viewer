<#
.SYNOPSIS
  Chengmen Paper Viewer - One-Click Windows Release Installer & Upgrader.

.DESCRIPTION
  Downloads the latest verified Release archive from GitHub Releases (with
  optional mirror acceleration), strictly verifies SHA-256 against manifest.json,
  installs PyMuPDF if missing, backs up any previous installation with full
  rollback metadata, cleans stale managed files, and installs the plugin for
  Antigravity, OpenAI Codex, or both.

.EXAMPLE
  irm https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/latest/download/install.ps1 | iex

.EXAMPLE
  .\install.ps1 -Target all -Mirror "https://ghfast.top/"
#>
[CmdletBinding()]
param(
    [string]$Version = "",
    [ValidateSet("stable", "beta")]
    [string]$Channel = "stable",
    [ValidateSet("antigravity", "codex", "all")]
    [string]$Target = "antigravity",
    [string]$Mirror = "",
    [string]$InstallDir = "",
    [string]$Repo = "JiangtaoDing/chengmen-paper-viewer",
    [switch]$SkipPip
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

$AllowedAssetHosts = @(
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
    "raw.githubusercontent.com"
)
$DefaultMirrors = @("https://ghfast.top/", "https://gh-proxy.com/")

function Write-Utf8NoBom([string]$Path, [string]$Text) {
    $parent = Split-Path $Path -Parent
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Text, $Utf8NoBom)
}

function Assert-AllowedAssetUrl([string]$Url, [string]$ManifestOriginUrl) {
    if (-not $Url) { throw "Empty asset URL in manifest.json." }
    $u = [System.Uri]$Url
    $h = $u.Host.ToLowerInvariant()
    $mUri = $null
    try { $mUri = [System.Uri]$ManifestOriginUrl } catch {}
    $isLocalTest = ($mUri -and $mUri.Scheme -eq "http" -and ($mUri.Host -eq "127.0.0.1" -or $mUri.Host -eq "localhost"))
    if ($u.Scheme -eq "http") {
        if ($isLocalTest -and ($h -eq "127.0.0.1" -or $h -eq "localhost")) { return }
        throw "Refused non-HTTPS asset URL in manifest.json: $Url"
    }
    if ($u.Scheme -ne "https") {
        throw "Refused non-HTTPS asset URL in manifest.json: $Url"
    }
    if ($AllowedAssetHosts -notcontains $h) {
        throw "Refused untrusted asset host '$h' in manifest.json."
    }
}

function Assert-UriAllowed([System.Uri]$UriObj, [string[]]$AllowedHosts, [bool]$AllowLocalHttp) {
    $h = $UriObj.Host.ToLowerInvariant()
    if ($UriObj.Scheme -eq "http") {
        if ($AllowLocalHttp -and ($h -eq "127.0.0.1" -or $h -eq "localhost")) { return }
        throw "Refused non-HTTPS URL: $($UriObj.AbsoluteUri)"
    }
    if ($UriObj.Scheme -ne "https") {
        throw "Refused non-HTTPS URL: $($UriObj.AbsoluteUri)"
    }
    if ($AllowLocalHttp -and ($h -eq "127.0.0.1" -or $h -eq "localhost")) { return }
    if ($AllowedHosts -notcontains $h) {
        throw "Refused untrusted host '$h' in URL: $($UriObj.AbsoluteUri)"
    }
}

function Invoke-SafeDownload([string]$Url, [string]$OutFile, [string[]]$AllowedHosts, [bool]$AllowLocalHttp, [int]$TimeoutSec, [long]$MaxBytes) {
    $curUri = New-Object System.Uri($Url)
    for ($hop = 0; $hop -le 5; $hop++) {
        Assert-UriAllowed -UriObj $curUri -AllowedHosts $AllowedHosts -AllowLocalHttp $AllowLocalHttp
        $req = [System.Net.HttpWebRequest][System.Net.WebRequest]::Create($curUri)
        $req.Method = "GET"
        $req.AllowAutoRedirect = $false
        $req.Timeout = $TimeoutSec * 1000
        $req.ReadWriteTimeout = $TimeoutSec * 1000
        $req.UserAgent = "chengmen-installer/1.1"
        $resp = $null
        try {
            $resp = [System.Net.HttpWebResponse]$req.GetResponse()
        } catch [System.Net.WebException] {
            if ($_.Exception.Response) {
                $resp = [System.Net.HttpWebResponse]$_.Exception.Response
            } else {
                throw
            }
        }
        try {
            $code = [int]$resp.StatusCode
            if ($code -in @(301, 302, 303, 307, 308)) {
                $loc = $resp.Headers["Location"]
                if (-not $loc) { throw "Redirect without Location header from $($curUri.AbsoluteUri)" }
                if ($hop -ge 5) { throw "Too many redirects from $Url" }
                $curUri = New-Object System.Uri($curUri, $loc)
                continue
            }
            if ($code -lt 200 -or $code -ge 300) {
                throw "HTTP $code downloading $($curUri.AbsoluteUri)"
            }
            if ($resp.ContentLength -gt $MaxBytes) {
                throw "Remote payload exceeds size limit ($($resp.ContentLength) > $MaxBytes bytes)"
            }
            $inStream = $resp.GetResponseStream()
            $outStream = [System.IO.File]::Create($OutFile)
            try {
                $buf = New-Object byte[] 65536
                [long]$total = 0
                while (($read = $inStream.Read($buf, 0, $buf.Length)) -gt 0) {
                    $total += $read
                    if ($total -gt $MaxBytes) {
                        throw "Download exceeded size cap ($MaxBytes bytes)"
                    }
                    $outStream.Write($buf, 0, $read)
                }
            } finally {
                $outStream.Dispose()
                if ($inStream) { $inStream.Dispose() }
            }
            return
        } finally {
            if ($resp) { $resp.Close() }
        }
    }
    throw "Too many redirects from $Url"
}

function Resolve-CandidateUrls([string]$TargetUrl, [string]$CustomMirror) {
    $list = New-Object System.Collections.Generic.List[hashtable]
    $seen = New-Object System.Collections.Generic.HashSet[string]
    $isGithub = $false
    try {
        $tu = [System.Uri]$TargetUrl
        $th = $tu.Host.ToLowerInvariant()
        $isGithub = ($tu.Scheme -eq "https") -and ($AllowedAssetHosts -contains $th)
    } catch {}
    if ($CustomMirror -and $isGithub) {
        $m = $CustomMirror.Trim()
        if (-not $m.StartsWith("https://")) { throw "Mirror URL must start with https://" }
        $mHost = ([System.Uri]$m).Host.ToLowerInvariant()
        $candUrl = if ($m.Contains("{url}")) { $m.Replace("{url}", $TargetUrl) } else { $m.TrimEnd("/") + "/" + $TargetUrl }
        if ($seen.Add($candUrl)) {
            $list.Add(@{ Url = $candUrl; AllowedHosts = @($AllowedAssetHosts + $mHost) })
        }
    }
    if ($seen.Add($TargetUrl)) {
        $list.Add(@{ Url = $TargetUrl; AllowedHosts = @($AllowedAssetHosts) })
    }
    if ($isGithub) {
        foreach ($fb in $DefaultMirrors) {
            $fbHost = ([System.Uri]$fb).Host.ToLowerInvariant()
            $candUrl = $fb.TrimEnd("/") + "/" + $TargetUrl
            if ($seen.Add($candUrl)) {
                $list.Add(@{ Url = $candUrl; AllowedHosts = @($AllowedAssetHosts + $fbHost) })
            }
        }
    }
    return $list
}

function Fetch-ValidManifest([object[]]$Candidates, [string]$OutFile, [string]$ManifestOriginUrl, [int]$TimeoutSec = 15) {
    $mUri = $null
    try { $mUri = [System.Uri]$ManifestOriginUrl } catch {}
    $allowLocal = [bool]($mUri -and $mUri.Scheme -eq "http" -and ($mUri.Host -eq "127.0.0.1" -or $mUri.Host -eq "localhost"))
    $lastErr = $null
    foreach ($c in $Candidates) {
        $u = [string]$c.Url
        $hosts = [string[]]$c.AllowedHosts
        try {
            Write-Host "  -> $u" -ForegroundColor DarkGray
            Invoke-SafeDownload -Url $u -OutFile $OutFile -AllowedHosts $hosts -AllowLocalHttp $allowLocal -TimeoutSec $TimeoutSec -MaxBytes 1048576
            $raw = [System.IO.File]::ReadAllText($OutFile, [System.Text.Encoding]::UTF8).TrimStart([char]0xFEFF)
            $parsed = $raw | ConvertFrom-Json
            if (-not $parsed -or -not $parsed.version -or -not $parsed.asset -or -not $parsed.asset.url -or -not $parsed.asset.sha256) {
                throw "Malformed manifest JSON from $u"
            }
            $verStr = ([string]$parsed.version).Trim()
            if ($verStr -notmatch "^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$") {
                throw "Invalid SemVer version '$verStr' in manifest from $u"
            }
            $sha = ([string]$parsed.asset.sha256).Trim().ToLowerInvariant()
            if ($sha -notmatch "^[0-9a-f]{64}$") {
                throw "Invalid SHA-256 format in manifest from $u"
            }
            Assert-AllowedAssetUrl ([string]$parsed.asset.url).Trim() $ManifestOriginUrl
            return $parsed
        } catch {
            $lastErr = $_.Exception.Message
            Write-Warning "Manifest source failed ($u): $lastErr"
            Remove-Item -LiteralPath $OutFile -Force -ErrorAction SilentlyContinue
        }
    }
    throw "All manifest sources failed. Last error: $lastErr"
}

function Install-IntoDir(
    [string]$DestDir,
    [string]$DataDir,
    [string]$SrcRoot,
    [System.Collections.Generic.HashSet[string]]$NewRelSet,
    [string]$Ver,
    [string]$ChannelName,
    [string]$ExpectedSha,
    [string]$DownloadedUrl,
    [string]$ReqHash,
    [string]$MirrorUrl,
    [bool]$ConfigureCodex,
    [string]$PythonExe,
    [string]$TargetTag = "default"
) {
    $DestDir = [System.IO.Path]::GetFullPath($DestDir)
    $DataDir = [System.IO.Path]::GetFullPath($DataDir)
    if ((Test-Path (Join-Path $DestDir ".git")) -or (Test-Path (Join-Path $DestDir ".chengmen_dev_lock"))) {
        throw "Refused to overwrite developer git/locked directory at $DestDir. Use git pull or specify a different -InstallDir."
    }

    $OldManaged = New-Object System.Collections.Generic.List[string]
    $OldVer = ""
    if (Test-Path (Join-Path $DestDir "plugin.json")) {
        try {
            $oldPj = [System.IO.File]::ReadAllText((Join-Path $DestDir "plugin.json"), [System.Text.Encoding]::UTF8).TrimStart([char]0xFEFF) | ConvertFrom-Json
            if ($oldPj.version) { $OldVer = [string]$oldPj.version }
        } catch {}
    }
    $OldRfPath = Join-Path $DestDir "release_files.json"
    $OldManagedSet = New-Object System.Collections.Generic.HashSet[string]
    if (Test-Path -LiteralPath $OldRfPath) {
        try {
            $oldRf = [System.IO.File]::ReadAllText($OldRfPath, [System.Text.Encoding]::UTF8).TrimStart([char]0xFEFF) | ConvertFrom-Json
            foreach ($item in $oldRf.files) {
                $p = if ($item.path) { [string]$item.path } else { [string]$item }
                if ($p) {
                    $normP = $p.Replace("\", "/")
                    if ($OldManagedSet.Add($normP)) { $OldManaged.Add($normP) }
                }
            }
        } catch {}
    }
    # Also include legacy mcp_app/dist artifacts removed in v1.1.3+ even on installs lacking release_files.json
    $LegacyMcpDist = Join-Path $DestDir "mcp_app\dist"
    if (Test-Path -LiteralPath $LegacyMcpDist -PathType Container) {
        Get-ChildItem -LiteralPath $LegacyMcpDist -Recurse -File -Force -ErrorAction SilentlyContinue | ForEach-Object {
            $relL = $_.FullName.Substring($DestDir.TrimEnd("\").Length + 1).Replace("\", "/")
            if ($OldManagedSet.Add($relL)) { $OldManaged.Add($relL) }
        }
    }

    Write-Host "      Installing to $DestDir ..." -ForegroundColor Green
    if ((Test-Path $DestDir) -and $OldVer) {
        $BaseBackupId = "v${OldVer}_" + (Get-Date -Format "yyyyMMdd_HHmmss") + "_${TargetTag}"
        $BackupId = $BaseBackupId
        $bkIdx = 1
        while (Test-Path -LiteralPath (Join-Path $DataDir ("updates\backups\" + $BackupId))) {
            $BackupId = "${BaseBackupId}_${bkIdx}"
            $bkIdx++
        }
        $BackupDir = Join-Path $DataDir ("updates\backups\" + $BackupId)
        $BackupFilesDir = Join-Path $BackupDir "files"
        New-Item -ItemType Directory -Path $BackupFilesDir -Force | Out-Null
        $BackedUp = New-Object System.Collections.Generic.List[string]
        $ToBackup = New-Object System.Collections.Generic.HashSet[string]
        foreach ($r in $NewRelSet) { [void]$ToBackup.Add($r) }
        foreach ($r in $OldManaged) { [void]$ToBackup.Add($r) }
        foreach ($r in $ToBackup) {
            $srcOld = Join-Path $DestDir ($r.Replace("/", "\"))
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
            backed_up_files = @($BackedUp.ToArray())
            added_files = @($AddedOnly.ToArray())
        }
        Write-Utf8NoBom (Join-Path $BackupDir "backup_meta.json") (($BackupMeta | ConvertTo-Json -Depth 4) + "`n")
        Write-Host "      Previous v$OldVer backed up to $BackupDir" -ForegroundColor DarkGray
    } else {
        New-Item -ItemType Directory -Path $DestDir -Force | Out-Null
    }

    # Copy all release files cleanly file-by-file (avoids PowerShell 5.1 Copy-Item -Recurse nesting existing folders)
    foreach ($rel in $NewRelSet) {
        $relWin = $rel.Replace("/", "\")
        $srcFile = Join-Path $SrcRoot $relWin
        $dstFile = Join-Path $DestDir $relWin
        $dstParent = Split-Path $dstFile -Parent
        if (-not (Test-Path -LiteralPath $dstParent)) {
            New-Item -ItemType Directory -Path $dstParent -Force | Out-Null
        }
        Copy-Item -LiteralPath $srcFile -Destination $dstFile -Force
    }

    # Clean stale managed files removed in the new release and prune empty parent directories
    $DestNormRoot = [System.IO.Path]::GetFullPath($DestDir).TrimEnd("\")
    foreach ($r in $OldManaged) {
        if (-not $NewRelSet.Contains($r) -and $r -ne ".chengmen_install.json") {
            $stalePath = Join-Path $DestDir ($r.Replace("/", "\"))
            if (Test-Path -LiteralPath $stalePath -PathType Leaf) {
                Remove-Item -LiteralPath $stalePath -Force -ErrorAction SilentlyContinue
                $curParent = Split-Path $stalePath -Parent
                while ($curParent) {
                    $curNorm = [System.IO.Path]::GetFullPath($curParent).TrimEnd("\")
                    if ($curNorm.Equals($DestNormRoot, [System.StringComparison]::OrdinalIgnoreCase)) { break }
                    if (-not $curNorm.StartsWith($DestNormRoot + "\", [System.StringComparison]::OrdinalIgnoreCase)) { break }
                    $remItems = @(Get-ChildItem -LiteralPath $curParent -Force -ErrorAction SilentlyContinue)
                    if ($remItems.Count -eq 0) {
                        Remove-Item -LiteralPath $curParent -Force -ErrorAction SilentlyContinue
                        $curParent = Split-Path $curParent -Parent
                    } else {
                        break
                    }
                }
            }
        }
    }

    if ($ConfigureCodex) {
        $mcpObj = @{
            mcpServers = @{
                chengmen_panel = @{
                    command = $PythonExe
                    cwd = $DestDir.Replace("\", "/")
                    args = @(
                        "-X", "utf8", "-B",
                        (Join-Path $DestDir "codex/native-sidebar/panel.py").Replace("\", "/")
                    )
                }
            }
        }
        Write-Utf8NoBom (Join-Path $DestDir ".mcp.json") (($mcpObj | ConvertTo-Json -Depth 6) + "`n")

        $mpDir = Split-Path $DestDir -Parent
        $mpPath = Join-Path $mpDir "marketplace.json"
        $mpObj = $null
        if (Test-Path -LiteralPath $mpPath) {
            try {
                $mpObj = [System.IO.File]::ReadAllText($mpPath, [System.Text.Encoding]::UTF8).TrimStart([char]0xFEFF) | ConvertFrom-Json
            } catch {
                $mpObj = $null
            }
        }
        $plugList = New-Object System.Collections.Generic.List[object]
        if ($mpObj -and $mpObj.plugins) {
            foreach ($p in $mpObj.plugins) {
                if ($p -and $p.name -ne "chengmen-paper-viewer") {
                    $plugList.Add($p)
                }
            }
        }
        $leaf = Split-Path $DestDir -Leaf
        $plugList.Add(@{
            name = "chengmen-paper-viewer"
            source = @{
                source = "local"
                path = "./$leaf"
            }
            policy = @{
                installation = "AVAILABLE"
                authentication = "ON_INSTALL"
            }
            category = "Productivity"
        })
        $finalMp = @{
            name = if ($mpObj -and $mpObj.name) { [string]$mpObj.name } else { "local-plugins" }
            interface = if ($mpObj -and $mpObj.interface) { $mpObj.interface } else { @{ displayName = "Local Plugins" } }
            plugins = @($plugList.ToArray())
        }
        Write-Utf8NoBom $mpPath (($finalMp | ConvertTo-Json -Depth 8) + "`n")
        Write-Host "      Registered Codex plugin manifest in $mpPath" -ForegroundColor Cyan
    }

    $StampObj = @{
        source = "release"
        version = $Ver
        channel = $ChannelName
        installed_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        asset_sha256 = $ExpectedSha
        downloaded_from = $DownloadedUrl
        requirements_hash = $ReqHash
    }
    Write-Utf8NoBom (Join-Path $DestDir ".chengmen_install.json") (($StampObj | ConvertTo-Json -Depth 4) + "`n")

    if ($MirrorUrl) {
        New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
        $UpdStatePath = Join-Path $DataDir "update_state.json"
        if (-not (Test-Path $UpdStatePath)) {
            $stObj = @{ schema_version = 1; policy = "notify"; channel = $ChannelName; mirror_url = $MirrorUrl.TrimEnd("/") + "/" }
            Write-Utf8NoBom $UpdStatePath (($stObj | ConvertTo-Json -Depth 4) + "`n")
        }
    }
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
                if (([int]$parts[0] -gt 3) -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 9)) {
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

if ($Target -eq "codex" -and $PSScriptRoot -and -not ($InstallDir -or $Version -or $SkipPip -or $Mirror) -and $Channel -eq "stable" -and $Repo -eq "JiangtaoDing/chengmen-paper-viewer") {
    $nativeInstaller = Join-Path $PSScriptRoot "codex/native-sidebar/install.py"
    if (Test-Path -LiteralPath $nativeInstaller) {
        & $PythonCmd $nativeInstaller
        if ($LASTEXITCODE -ne 0) { throw "Codex native panel installation failed." }
        return
    }
}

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
    $Manifest = Fetch-ValidManifest -Candidates (Resolve-CandidateUrls $ManifestUrl $Mirror) -OutFile $ManifestFile -ManifestOriginUrl $ManifestUrl -TimeoutSec 15
    $Ver = [string]$Manifest.version
    $AssetUrl = ([string]$Manifest.asset.url).Trim()
    $ExpectedSha = ([string]$Manifest.asset.sha256).Trim().ToLowerInvariant()
    Write-Host "      Target Release: v$Ver ($($Manifest.channel))" -ForegroundColor Cyan

    # 3. Download & SHA-256 verify zip
    Write-Host "[3/5] Downloading release archive & verifying SHA-256..." -ForegroundColor Green
    $ZipFile = Join-Path $TmpRoot ("chengmen-paper-viewer-v$Ver.zip")
    $DownloadedUrl = $null
    $mUriObj = $null
    try { $mUriObj = [System.Uri]$ManifestUrl } catch {}
    $AllowLocalAssetHttp = [bool]($mUriObj -and $mUriObj.Scheme -eq "http" -and ($mUriObj.Host -eq "127.0.0.1" -or $mUriObj.Host -eq "localhost"))
    foreach ($c in (Resolve-CandidateUrls $AssetUrl $Mirror)) {
        $u = [string]$c.Url
        $hosts = [string[]]$c.AllowedHosts
        try {
            Write-Host "  -> $u" -ForegroundColor DarkGray
            Invoke-SafeDownload -Url $u -OutFile $ZipFile -AllowedHosts $hosts -AllowLocalHttp $AllowLocalAssetHttp -TimeoutSec 60 -MaxBytes 52428800
            $ActualSha = (Get-FileHash -LiteralPath $ZipFile -Algorithm SHA256).Hash.ToLowerInvariant()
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

    $UnpackDir = Join-Path $TmpRoot "unpacked"
    New-Item -ItemType Directory -Path $UnpackDir -Force | Out-Null
    $UnpackResolved = [System.IO.Path]::GetFullPath($UnpackDir).TrimEnd("\") + "\"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zipCheck = [System.IO.Compression.ZipFile]::OpenRead($ZipFile)
    try {
        [long]$TotalUncompressed = 0
        foreach ($ent in $zipCheck.Entries) {
            $eName = $ent.FullName.Replace("\", "/")
            if ($eName -eq "" -or $eName -eq "." -or $eName -eq "./") { continue }
            if ($eName.StartsWith("/") -or $eName.Contains(":") -or ($eName.Split("/") -contains "..")) {
                throw "Zip-Slip path traversal detected in archive entry: $($ent.FullName)"
            }
            $TotalUncompressed += [long]$ent.Length
            if ($TotalUncompressed -gt 209715200) {
                throw "Release archive exceeds maximum uncompressed size limit (200 MiB)."
            }
            $dstCand = [System.IO.Path]::GetFullPath((Join-Path $UnpackDir $ent.FullName))
            $dstNorm = $dstCand.TrimEnd("\")
            $rootNorm = $UnpackResolved.TrimEnd("\")
            if ($dstNorm -ne $rootNorm -and (-not $dstCand.StartsWith($UnpackResolved, [System.StringComparison]::OrdinalIgnoreCase))) {
                throw "Zip-Slip target escapes unpack directory: $($ent.FullName)"
            }
        }
    } finally {
        $zipCheck.Dispose()
    }
    Expand-Archive -LiteralPath $ZipFile -DestinationPath $UnpackDir -Force
    $SrcRoot = $UnpackDir
    if (-not (Test-Path (Join-Path $SrcRoot "plugin.json"))) {
        $subDirs = Get-ChildItem -LiteralPath $UnpackDir -Directory -Force
        if ($subDirs.Count -eq 1 -and (Test-Path (Join-Path $subDirs[0].FullName "plugin.json"))) {
            $SrcRoot = $subDirs[0].FullName
        } else {
            throw "Release archive does not contain plugin.json."
        }
    }

    # Collect new release relative paths (include hidden dotfiles such as .mcp.json and .codex-plugin/plugin.json)
    $NewRelSet = New-Object System.Collections.Generic.HashSet[string]
    Get-ChildItem -LiteralPath $SrcRoot -Recurse -File -Force | ForEach-Object {
        $rel = $_.FullName.Substring($SrcRoot.Length + 1).Replace("\", "/")
        [void]$NewRelSet.Add($rel)
    }

    if ($Target -ne "antigravity" -and (-not $NewRelSet.Contains("codex/native-sidebar/panel.py") -or -not $NewRelSet.Contains("codex/native-sidebar/mcp_bridge.js"))) {
        throw "Archive predates native panels. Run python codex/native-sidebar/install.py from the main checkout."
    }
    Write-Host "[4/5] Installing release files (target=$Target)..." -ForegroundColor Green
    $AgyDataDir = Join-Path $HOME ".gemini\antigravity\plugin_data\chengmen-paper-viewer"
    if (-not (Test-Path (Split-Path $AgyDataDir -Parent))) {
        $AgyDataDir = Join-Path $HOME ".chengmen_paper_viewer"
    }
    $CodexDataDir = Join-Path $HOME ".chengmen_paper_viewer"
    $InstalledDirs = New-Object System.Collections.Generic.List[string]

    if ($InstallDir) {
        if ($Target -eq "all") {
            throw "Cannot combine -InstallDir with -Target all. Specify -Target antigravity or -Target codex."
        }
        $isCodex = ($Target -eq "codex")
        Install-IntoDir -DestDir $InstallDir -DataDir $(if ($isCodex) { $CodexDataDir } else { $AgyDataDir }) `
            -SrcRoot $SrcRoot -NewRelSet $NewRelSet -Ver $Ver -ChannelName ([string]$Manifest.channel) `
            -ExpectedSha $ExpectedSha -DownloadedUrl $DownloadedUrl -ReqHash ([string]$Manifest.requirements_hash) `
            -MirrorUrl $Mirror -ConfigureCodex $isCodex -PythonExe $PythonCmd -TargetTag $(if ($isCodex) { "codex" } else { "antigravity" })
        $InstalledDirs.Add($InstallDir)
    } else {
        if ($Target -eq "antigravity" -or $Target -eq "all") {
            $agyDir = Join-Path $HOME ".gemini\config\plugins\chengmen-paper-viewer"
            Install-IntoDir -DestDir $agyDir -DataDir $AgyDataDir `
                -SrcRoot $SrcRoot -NewRelSet $NewRelSet -Ver $Ver -ChannelName ([string]$Manifest.channel) `
                -ExpectedSha $ExpectedSha -DownloadedUrl $DownloadedUrl -ReqHash ([string]$Manifest.requirements_hash) `
                -MirrorUrl $Mirror -ConfigureCodex $false -PythonExe $PythonCmd -TargetTag "antigravity"
            $InstalledDirs.Add($agyDir)
        }
        if ($Target -eq "codex" -or $Target -eq "all") {
            $codexDir = Join-Path $HOME ".agents\plugins\chengmen-paper-viewer"
            Install-IntoDir -DestDir $codexDir -DataDir $CodexDataDir `
                -SrcRoot $SrcRoot -NewRelSet $NewRelSet -Ver $Ver -ChannelName ([string]$Manifest.channel) `
                -ExpectedSha $ExpectedSha -DownloadedUrl $DownloadedUrl -ReqHash ([string]$Manifest.requirements_hash) `
                -MirrorUrl $Mirror -ConfigureCodex $true -PythonExe $PythonCmd -TargetTag "codex"
            $InstalledDirs.Add($codexDir)
        }
    }

    Write-Host "[5/5] Done! Installed Chengmen Paper Viewer v$Ver." -ForegroundColor Green
    Write-Host ""
    foreach ($d in $InstalledDirs) {
        Write-Host "  Plugin path : $d" -ForegroundColor White
    }
    Write-Host "  Auto-update : Enabled (toolbar version badge -> one-click or idle auto-update)" -ForegroundColor White
    if ($Target -eq "codex") {
        Write-Host "  Next step   : Open OpenAI Codex -> Local Plugins -> Enable Chengmen Paper Viewer" -ForegroundColor Cyan
    } elseif ($Target -eq "all") {
        Write-Host "  Next step   : Open Antigravity (UI Plugins) and/or OpenAI Codex (Local Plugins)" -ForegroundColor Cyan
    } else {
        Write-Host "  Next step   : Open Antigravity -> UI Plugins -> Chengmen Paper Viewer" -ForegroundColor Cyan
    }
    Write-Host ""
} finally {
    Remove-Item -LiteralPath $TmpRoot -Recurse -Force -ErrorAction SilentlyContinue
}
