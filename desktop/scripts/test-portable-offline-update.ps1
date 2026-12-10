param(
    [string]$BaselinePortableRoot,

    [string]$LayeredReleaseRoot,

    [string]$ReleaseId,

    [ValidateSet("application", "runtime")]
    [string]$UpdateKind = "application",

    [string]$RuntimeVersion,

    [string]$MinAppVersion,

    [string]$MaxAppVersion,

    [string]$BootstrapDistRoot,

    [string]$OfflinePackagePath,

    [string]$WorkRoot,

    [string]$Channel = "stable",

    [int]$TimeoutSeconds = 240,

    [switch]$KeepWorkRoot
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Get-FullPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    return [System.IO.Path]::GetFullPath($Path)
}

function Ensure-Directory {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    New-Item -ItemType Directory -Force -Path $Path | Out-Null
}

function Assert-RequiredPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,

        [Parameter(Mandatory = $true)]
        [string]$Description
    )

    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Missing required ${Description}: $Path"
    }
}

function Load-JsonFile {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    return Get-Content -Raw -LiteralPath $Path | ConvertFrom-Json
}

function Write-Utf8File {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,

        [Parameter(Mandatory = $true)]
        [string]$Content
    )

    Ensure-Directory -Path (Split-Path -Parent $Path)
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content, $utf8NoBom)
}

function Copy-DirectoryTree {
    param(
        [Parameter(Mandatory = $true)]
        [string]$SourcePath,

        [Parameter(Mandatory = $true)]
        [string]$DestinationPath
    )

    if (Test-Path -LiteralPath $DestinationPath) { throw "Refusing to overwrite acceptance copy: $DestinationPath" }
    $sourceFull = (Get-FullPath $SourcePath).TrimEnd('\')
    $destinationFull = (Get-FullPath $DestinationPath).TrimEnd('\')
    if ($destinationFull.StartsWith($sourceFull + '\', [System.StringComparison]::OrdinalIgnoreCase)) { throw "Acceptance copy must be outside source portable root." }
    if ((Get-Item -LiteralPath $SourcePath).Attributes -band [System.IO.FileAttributes]::ReparsePoint) { throw "Reparse source is not allowed: $SourcePath" }
    foreach ($entry in (Get-ChildItem -LiteralPath $SourcePath -Recurse -Force)) {
        if ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { throw "Reparse entry is not allowed: $($entry.FullName)" }
    }
    Ensure-Directory -Path $DestinationPath
    & robocopy.exe $SourcePath $DestinationPath /E /R:2 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Host
    if ($LASTEXITCODE -ge 8) {
        throw "robocopy failed with exit code $LASTEXITCODE"
    }
}

function Get-FileSha256 {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        try {
            $hashBytes = $sha256.ComputeHash($stream)
            return ([System.BitConverter]::ToString($hashBytes)).Replace("-", "").ToLowerInvariant()
        }
        finally {
            $stream.Dispose()
        }
    }
    finally {
        $sha256.Dispose()
    }
}

function Get-ReleaseSortKey {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Value
    )

    if ($Value -notmatch '^v?(\d+)\.(\d+)\.(\d+)(?:-.+)?$') {
        throw "Release id must use v<major>.<minor>.<patch> format: $Value"
    }
    return ([int64]$Matches[1] * 1000000000000) + ([int64]$Matches[2] * 1000000) + [int64]$Matches[3]
}

function Resolve-DefaultLayeredReleaseRoot {
    param(
        [Parameter(Mandatory = $true)]
        [string]$DesktopRoot
    )

    $packageJson = Load-JsonFile -Path (Join-Path $DesktopRoot "package.json")
    return Join-Path (Join-Path $DesktopRoot "release") ([string]$packageJson.version)
}

function Resolve-DefaultReleaseId {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LayeredRoot
    )

    $releasesRoot = Join-Path $LayeredRoot "releases"
    Assert-RequiredPath -Path $releasesRoot -Description "layered releases directory"
    $releaseDirs = @(Get-ChildItem -LiteralPath $releasesRoot -Directory | Where-Object {
        $_.Name -match '^v\d+\.\d+\.\d+$' -and (Test-Path -LiteralPath (Join-Path $_.FullName "manifest.json"))
    })
    if ($releaseDirs.Count -ne 1) {
        throw "Expected exactly one release manifest directory under $releasesRoot, found $($releaseDirs.Count). Pass -ReleaseId explicitly."
    }
    return [string]$releaseDirs[0].Name
}

function Resolve-DefaultBaselinePortableRoot {
    param(
        [Parameter(Mandatory = $true)]
        [string]$DesktopRoot,

        [Parameter(Mandatory = $true)]
        [string]$TargetReleaseId
    )

    $releaseRoot = Join-Path $DesktopRoot "release"
    Assert-RequiredPath -Path $releaseRoot -Description "desktop release root"
    $targetKey = Get-ReleaseSortKey -Value $TargetReleaseId
    $candidateList = New-Object System.Collections.Generic.List[object]
    foreach ($releaseDir in (Get-ChildItem -LiteralPath $releaseRoot -Directory)) {
        $portableRoots = @(Get-ChildItem -LiteralPath $releaseDir.FullName -Directory -Filter "NeoTTS-Portable*" | Where-Object {
                $_.Name -eq "NeoTTS-Portable" -or $_.Name -eq "NeoTTS-Portable-cu128" -or $_.Name -eq "NeoTTS-Portable-cu118"
            })
        foreach ($portableRoot in $portableRoots) {
            $currentPath = Join-Path $portableRoot.FullName "state\current.json"
            if (-not (Test-Path -LiteralPath $currentPath)) {
                continue
            }
            $state = Load-JsonFile -Path $currentPath
            $release = [string]$state.releaseId
            if ([string]::IsNullOrWhiteSpace($release)) {
                continue
            }
            $key = Get-ReleaseSortKey -Value $release
            if ($key -ge $targetKey) {
                continue
            }

            $runtimePriority = switch ($portableRoot.Name) {
                "NeoTTS-Portable-cu128" { 0; break }
                "NeoTTS-Portable" { 1; break }
                "NeoTTS-Portable-cu118" { 2; break }
                default { 3 }
            }
            $candidateList.Add([pscustomobject]@{
                    Path             = $portableRoot.FullName
                    ReleaseId        = $release
                    Key              = $key
                    RuntimePriority  = $runtimePriority
                    LastWriteTimeUtc = $portableRoot.LastWriteTimeUtc
                }) | Out-Null
        }
    }
    $candidates = @($candidateList | Sort-Object -Property `
        @{ Expression = "Key"; Descending = $true },
        @{ Expression = "RuntimePriority"; Ascending = $true },
        @{ Expression = "LastWriteTimeUtc"; Descending = $true })

    if ($null -eq $candidates -or $candidates.Count -eq 0) {
        throw "Could not auto-detect a baseline NeoTTS-Portable* release older than $TargetReleaseId. Pass -BaselinePortableRoot."
    }
    return [string]$candidates[0].Path
}

function Read-OfflineManifest {
    param([string]$ArchivePath, [string]$UpdateId)
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::OpenRead($ArchivePath)
    try {
        $entry = $archive.GetEntry("releases/$UpdateId/manifest.json")
        if ($null -eq $entry) { throw "Offline ZIP has no manifest for $UpdateId" }
        $reader = New-Object System.IO.StreamReader($entry.Open())
        try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        if ([string]$manifest.releaseId -ne $UpdateId) { throw "Offline manifest identity mismatch" }
        return $manifest
    } finally { $archive.Dispose() }
}

function Stop-PortableProcesses {
    param(
        [Parameter(Mandatory = $true)]
        [string]$PortableRoot
    )

    $normalizedRoot = (Get-FullPath -Path $PortableRoot).TrimEnd('\') + '\'
    $processes = Get-CimInstance Win32_Process | Where-Object {
        $exe = [string]$_.ExecutablePath
        -not [string]::IsNullOrWhiteSpace($exe) -and $exe.StartsWith($normalizedRoot, [System.StringComparison]::OrdinalIgnoreCase)
    }
    foreach ($process in $processes) {
        try {
            Stop-Process -Id $process.ProcessId -Force -ErrorAction Stop
        }
        catch {
            Write-Warning "Failed to stop process $($process.ProcessId): $($_.Exception.Message)"
        }
    }
}

function Test-UpdatedState {
    param(
        [Parameter(Mandatory = $true)]
        [string]$PortableRoot,

        [Parameter(Mandatory = $true)]
        [string]$TargetReleaseId,

        [Parameter(Mandatory = $true)]
        [object]$Manifest,

        [Parameter(Mandatory = $true)]
        [object]$BaselineState,

        [Parameter(Mandatory = $true)]
        [string]$OfflineZipName
    )

    $currentPath = Join-Path $PortableRoot "state\current.json"
    if (-not (Test-Path -LiteralPath $currentPath)) {
        return $false
    }
    $current = Load-JsonFile -Path $currentPath
    if ([string]$current.releaseId -ne $TargetReleaseId) {
        return $false
    }
    if (Test-Path -LiteralPath (Join-Path $PortableRoot "state\pending-switch.json")) {
        return $false
    }
    $lastKnownGoodPath = Join-Path $PortableRoot "state\last-known-good.json"
    if (-not (Test-Path -LiteralPath $lastKnownGoodPath)) {
        return $false
    }
    $lastKnownGood = Load-JsonFile -Path $lastKnownGoodPath
    if ([string]$lastKnownGood.releaseId -ne $TargetReleaseId) {
        return $false
    }
    foreach ($packageProperty in $Manifest.packages.PSObject.Properties) {
        foreach ($descriptor in @($current, $lastKnownGood)) {
            $installed = $descriptor.packages.PSObject.Properties[$packageProperty.Name]
            if ($null -eq $installed -or [string]$installed.Value.version -ne [string]$packageProperty.Value.version) { return $false }
        }
        $packageDir = Join-Path $PortableRoot ("packages\{0}\{1}" -f $packageProperty.Name, [string]$packageProperty.Value.version)
        if (-not (Test-Path -LiteralPath $packageDir)) {
            return $false
        }
    }
    foreach ($property in $BaselineState.packages.PSObject.Properties) {
        if ($null -ne $Manifest.packages.PSObject.Properties[$property.Name]) { continue }
        foreach ($descriptor in @($current, $lastKnownGood)) {
            $installed = $descriptor.packages.PSObject.Properties[$property.Name]
            if ($null -eq $installed -or [string]$installed.Value.version -ne [string]$property.Value.version) { return $false }
        }
    }
    $previousPath = Join-Path $PortableRoot 'state\previous.json'
    if (-not (Test-Path -LiteralPath $previousPath)) { return $false }
    $previous = Load-JsonFile $previousPath
    if ([string]$previous.releaseId -ne [string]$BaselineState.releaseId) { return $false }
    foreach ($property in $BaselineState.packages.PSObject.Properties) {
        $old = $previous.packages.PSObject.Properties[$property.Name]
        if ($null -eq $old -or [string]$old.Value.version -ne [string]$property.Value.version) { return $false }
    }
    $sessionPath = Join-Path $PortableRoot ("cache\staging\{0}\session.json" -f [string]$Manifest.releaseId)
    if (-not (Test-Path -LiteralPath $sessionPath)) { return $false }
    if ((Load-JsonFile $sessionPath).status -ne 'applied') { return $false }
    foreach ($forbiddenPath in @(
            (Join-Path $PortableRoot $OfflineZipName),
            (Join-Path $PortableRoot ("cache\offline-update\inbox\{0}" -f $OfflineZipName)),
            (Join-Path $PortableRoot ("cache\offline-update\failed\{0}" -f $OfflineZipName)),
            (Join-Path $PortableRoot ("cache\offline-update\invalid\{0}" -f $OfflineZipName))
        )) {
        if (Test-Path -LiteralPath $forbiddenPath) {
            return $false
        }
    }
    return $true
}

function Get-OfflineFailurePath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$PortableRoot,

        [Parameter(Mandatory = $true)]
        [string]$OfflineZipName
    )

    foreach ($relativePath in @(
            ("cache\offline-update\failed\{0}" -f $OfflineZipName),
            ("cache\offline-update\invalid\{0}" -f $OfflineZipName)
        )) {
        $path = Join-Path $PortableRoot $relativePath
        if (Test-Path -LiteralPath $path) {
            return $path
        }
    }
    return ""
}

function Get-DiagnosticSummary {
    param(
        [Parameter(Mandatory = $true)]
        [string]$PortableRoot
    )

    $paths = @(
        "state\current.json",
        "state\pending-switch.json",
        "state\last-known-good.json",
        "state\failed-release.json"
    )
    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($relativePath in $paths) {
        $path = Join-Path $PortableRoot $relativePath
        if (Test-Path -LiteralPath $path) {
            $lines.Add("[$relativePath]")
            $lines.Add((Get-Content -Raw -LiteralPath $path))
        }
    }
    $launcherLogRoot = Join-Path $PortableRoot "data\logs"
    if (Test-Path -LiteralPath $launcherLogRoot) {
        $latestLog = Get-ChildItem -LiteralPath $launcherLogRoot -File | Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($null -ne $latestLog) {
            $lines.Add("[latest launcher log: $($latestLog.FullName)]")
            Get-Content -LiteralPath $latestLog.FullName -Tail 80 | ForEach-Object {
                $lines.Add($_)
            }
        }
    }

    $offlineRoot = Join-Path $PortableRoot "cache\offline-update"
    if (Test-Path -LiteralPath $offlineRoot) {
        $lines.Add("[cache\offline-update]")
        Get-ChildItem -LiteralPath $offlineRoot -Recurse -File | ForEach-Object {
            $lines.Add($_.FullName)
        }
    }
    return ($lines -join [Environment]::NewLine)
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$desktopRoot = Split-Path -Parent $scriptDir

$layeredRootPath = ""
if ([string]::IsNullOrWhiteSpace($OfflinePackagePath)) {
    if ([string]::IsNullOrWhiteSpace($LayeredReleaseRoot)) { $LayeredReleaseRoot = Resolve-DefaultLayeredReleaseRoot -DesktopRoot $desktopRoot }
    $layeredRootPath = Get-FullPath -Path $LayeredReleaseRoot
    Assert-RequiredPath -Path $layeredRootPath -Description "layered release root"
}
if ($UpdateKind -eq 'runtime') {
    if ([string]::IsNullOrWhiteSpace($RuntimeVersion) -and -not [string]::IsNullOrWhiteSpace($OfflinePackagePath) -and (Split-Path -Leaf $OfflinePackagePath) -match '^NeoTTS-Runtime-(py\d+-(?:cu118|cu128)-v\d+)\.zip$') { $RuntimeVersion = $Matches[1] }
    if ($RuntimeVersion -notmatch '^py\d+-(?:cu118|cu128)-v\d+$') { throw 'Pass -RuntimeVersion py311-cu118|cu128-vN for runtime acceptance.' }
    $updateId = "runtime-$RuntimeVersion"
    $expectedZipName = "NeoTTS-Runtime-$RuntimeVersion.zip"
    if ([string]::IsNullOrWhiteSpace($BaselinePortableRoot)) { throw 'Runtime acceptance requires explicit -BaselinePortableRoot.' }
} else {
    if ([string]::IsNullOrWhiteSpace($ReleaseId) -and -not [string]::IsNullOrWhiteSpace($OfflinePackagePath) -and (Split-Path -Leaf $OfflinePackagePath) -match '^NeoTTS-Update-(v\d+\.\d+\.\d+)\.zip$') { $ReleaseId = $Matches[1] }
    if ([string]::IsNullOrWhiteSpace($ReleaseId)) { $ReleaseId = Resolve-DefaultReleaseId -LayeredRoot $layeredRootPath }
    if ($ReleaseId -notmatch '^v\d+\.\d+\.\d+$') { throw "ReleaseId must use v<major>.<minor>.<patch> format: $ReleaseId" }
    $updateId = $ReleaseId
    $expectedZipName = "NeoTTS-Update-$ReleaseId.zip"
}

if ([string]::IsNullOrWhiteSpace($BaselinePortableRoot)) {
    $BaselinePortableRoot = Resolve-DefaultBaselinePortableRoot -DesktopRoot $desktopRoot -TargetReleaseId $ReleaseId
}
$baselinePortablePath = Get-FullPath -Path $BaselinePortableRoot
Assert-RequiredPath -Path $baselinePortablePath -Description "baseline portable root"
Assert-RequiredPath -Path (Join-Path $baselinePortablePath "NeoTTS.exe") -Description "baseline portable bootstrap"
Assert-RequiredPath -Path (Join-Path $baselinePortablePath "portable.flag") -Description "baseline portable flag"
Assert-RequiredPath -Path (Join-Path $baselinePortablePath "state\current.json") -Description "baseline current state"

$baselineState = Load-JsonFile -Path (Join-Path $baselinePortablePath "state\current.json")
if ([string]$baselineState.distributionKind -ne "portable") {
    throw "Baseline current.json must describe a portable distribution."
}
if (Test-Path -LiteralPath (Join-Path $baselinePortablePath 'state\pending-switch.json')) { throw 'Baseline has an unfinished pending switch; use a stable portable baseline.' }
foreach ($property in $baselineState.packages.PSObject.Properties) {
    $rootProperty = $property.Value.PSObject.Properties['root']
    if ($null -ne $rootProperty -and -not [string]::IsNullOrWhiteSpace([string]$rootProperty.Value)) { throw 'Acceptance baseline must use relocatable package descriptors without explicit root paths.' }
}
if ($UpdateKind -eq 'application' -and (Get-ReleaseSortKey -Value ([string]$baselineState.releaseId)) -ge (Get-ReleaseSortKey -Value $ReleaseId)) {
    throw "Baseline release $($baselineState.releaseId) must be older than target $ReleaseId."
}

if ($UpdateKind -eq 'runtime') { $ReleaseId = [string]$baselineState.releaseId }
if ([string]::IsNullOrWhiteSpace($BootstrapDistRoot)) { $BootstrapDistRoot = Join-Path (Split-Path -Parent $desktopRoot) 'launcher\dist' }
foreach ($binary in @('NeoTTS.exe', 'NeoTTSUpdateAgent.exe')) { Assert-RequiredPath -Path (Join-Path $BootstrapDistRoot $binary) -Description 'newly built launcher binary' }

if ([string]::IsNullOrWhiteSpace($WorkRoot)) {
    $WorkRoot = Join-Path ([System.IO.Path]::GetTempPath()) "neo-tts-portable-offline-update-tests"
}
$workRootPath = Get-FullPath -Path $WorkRoot
$sourcePrefix = $baselinePortablePath.TrimEnd('\') + '\'
if ($workRootPath.TrimEnd('\') -eq $baselinePortablePath.TrimEnd('\') -or $workRootPath.StartsWith($sourcePrefix, [System.StringComparison]::OrdinalIgnoreCase)) { throw 'WorkRoot must be outside the source baseline.' }
Ensure-Directory -Path $workRootPath
$testRoot = Join-Path $workRootPath ("run-{0}" -f ([System.Guid]::NewGuid().ToString("N")))
$portableRoot = Join-Path $testRoot "NeoTTS-Portable"
$offlineOutputRoot = Join-Path $testRoot "offline-package"
Ensure-Directory -Path $testRoot
Ensure-Directory -Path $offlineOutputRoot

try {
    if ([string]::IsNullOrWhiteSpace($OfflinePackagePath)) {
        if ($UpdateKind -eq 'runtime') {
            if ([string]::IsNullOrWhiteSpace($MinAppVersion)) { throw 'Building runtime acceptance package requires -MinAppVersion.' }
            $runtimeArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $scriptDir 'build-offline-update-package.ps1'), '-LayeredReleaseRoot', $layeredRootPath, '-UpdateKind', 'runtime', '-RuntimeVersion', $RuntimeVersion, '-MinAppVersion', $MinAppVersion, '-OutputRoot', $offlineOutputRoot)
            if (-not [string]::IsNullOrWhiteSpace($MaxAppVersion)) { $runtimeArgs += @('-MaxAppVersion', $MaxAppVersion) }
            & powershell.exe @runtimeArgs
        } else {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $scriptDir "build-offline-update-package.ps1") `
            -LayeredReleaseRoot $layeredRootPath `
            -ReleaseId $ReleaseId `
            -Channel $Channel `
            -BaselinePortableRoot $baselinePortablePath `
            -OutputRoot $offlineOutputRoot
        }
        if ($LASTEXITCODE -ne 0) {
            throw "build-offline-update-package.ps1 failed with exit code $LASTEXITCODE"
        }
        $OfflinePackagePath = Join-Path $offlineOutputRoot $expectedZipName
    }

    $offlinePackageFullPath = Get-FullPath -Path $OfflinePackagePath
    Assert-RequiredPath -Path $offlinePackageFullPath -Description "offline update package"
    $offlineZipName = Split-Path -Leaf $offlinePackageFullPath
    if ($offlineZipName -ne $expectedZipName) { throw "Offline package name mismatch: expected=$expectedZipName actual=$offlineZipName" }
    $manifest = Read-OfflineManifest -ArchivePath $offlinePackageFullPath -UpdateId $updateId
    $manifestKind = if ($null -eq $manifest.PSObject.Properties['updateKind']) { 'application' } else { [string]$manifest.updateKind }
    if ($manifestKind -ne $UpdateKind) { throw 'Offline manifest updateKind does not match requested acceptance mode.' }
    Copy-DirectoryTree -SourcePath $baselinePortablePath -DestinationPath $portableRoot
    foreach ($binary in @('NeoTTS.exe', 'NeoTTSUpdateAgent.exe')) { Copy-Item -LiteralPath (Join-Path $BootstrapDistRoot $binary) -Destination (Join-Path $portableRoot $binary) -Force }
    Write-Utf8File -Path (Join-Path $portableRoot 'update-service.json') -Content '{"enabled":false,"baseUrl":"","latestUrl":""}'
    Copy-Item -LiteralPath $offlinePackageFullPath -Destination (Join-Path $portableRoot $offlineZipName) -Force

    Write-Host "[test-portable-offline-update] Baseline: $($baselineState.releaseId) -> Target: $ReleaseId"
    Write-Host "[test-portable-offline-update] Portable root: $portableRoot"
    Write-Host "[test-portable-offline-update] Offline package: $offlinePackageFullPath"

    $process = Start-Process -FilePath (Join-Path $portableRoot "NeoTTS.exe") -WorkingDirectory $portableRoot -WindowStyle Hidden -PassThru
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $success = $false
    while ((Get-Date) -lt $deadline) {
        if (Test-UpdatedState -PortableRoot $portableRoot -TargetReleaseId $ReleaseId -Manifest $manifest -BaselineState $baselineState -OfflineZipName $offlineZipName) {
            $success = $true
            break
        }
        $offlineFailurePath = Get-OfflineFailurePath -PortableRoot $portableRoot -OfflineZipName $offlineZipName
        if (-not [string]::IsNullOrWhiteSpace($offlineFailurePath)) {
            $diagnostics = Get-DiagnosticSummary -PortableRoot $portableRoot
            throw "Portable offline update failed and moved the archive to $offlineFailurePath.`n$diagnostics"
        }
        Start-Sleep -Seconds 2
    }

    if (-not $success) {
        $diagnostics = Get-DiagnosticSummary -PortableRoot $portableRoot
        throw "Portable offline update acceptance test timed out after ${TimeoutSeconds}s.`n$diagnostics"
    }

    Stop-PortableProcesses -PortableRoot $portableRoot
    Write-Host "[test-portable-offline-update] PASS: current.json, last-known-good.json, package roots, pending switch cleanup, and offline archive cleanup all matched $ReleaseId."
    if ($KeepWorkRoot) {
        Write-Host "[test-portable-offline-update] Kept work root: $testRoot"
    }
}
catch {
    Stop-PortableProcesses -PortableRoot $portableRoot
    if ($KeepWorkRoot) {
        Write-Host "[test-portable-offline-update] Kept work root after failure: $testRoot"
    }
    throw
}
finally {
    if (-not $KeepWorkRoot) {
        Write-Host "[test-portable-offline-update] Work root: $testRoot"
    }
}
