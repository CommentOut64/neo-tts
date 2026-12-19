param(
    [Parameter(Mandatory = $true)]
    [string]$LayeredReleaseRoot,

    [string]$ReleaseId,

    [ValidateSet("application", "runtime")]
    [string]$UpdateKind = "application",

    [string]$RuntimeVersion,

    [string]$MinAppVersion,

    [string]$MaxAppVersion,

    [ValidateSet("portable")]
    [string]$Distribution = "portable",

    [string]$Channel = "stable",

    [string]$OutputRoot,

    [string]$BaselinePortableRoot,

    [string]$BaselineCurrentJson,

    [string[]]$IncludePackages,

    [switch]$Full
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Get-FullPath {
    param([Parameter(Mandatory = $true)][string]$Path)
    return [System.IO.Path]::GetFullPath($Path)
}

function Ensure-Directory {
    param([Parameter(Mandatory = $true)][string]$Path)
    New-Item -ItemType Directory -Force -Path $Path | Out-Null
}

function Assert-RequiredPath {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Description
    )
    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Missing required offline update ${Description}: $Path"
    }
}

function Load-JsonFile {
    param([Parameter(Mandatory = $true)][string]$Path)
    return Get-Content -Raw -LiteralPath $Path | ConvertFrom-Json
}

function Get-OptionalProperty {
    param(
        [Parameter(Mandatory = $true)][object]$Object,
        [Parameter(Mandatory = $true)][string]$Name
    )
    $property = $Object.PSObject.Properties[$Name]
    if ($null -ne $property) { return $property.Value }
    return $null
}

function Write-Utf8NoBomFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Content
    )
    Ensure-Directory -Path (Split-Path -Parent $Path)
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content, $encoding)
}

function Get-FileSha256 {
    param([Parameter(Mandatory = $true)][string]$Path)
    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        try {
            $hashBytes = $sha256.ComputeHash($stream)
            return ([System.BitConverter]::ToString($hashBytes)).Replace("-", "").ToLowerInvariant()
        } finally {
            $stream.Dispose()
        }
    } finally {
        $sha256.Dispose()
    }
}

function Copy-ReleaseObject {
    param(
        [Parameter(Mandatory = $true)][string]$SourcePath,
        [Parameter(Mandatory = $true)][string]$TargetRoot,
        [Parameter(Mandatory = $true)][string]$RelativePath
    )
    $targetPath = Join-Path $TargetRoot $RelativePath
    Ensure-Directory -Path (Split-Path -Parent $targetPath)
    Copy-Item -LiteralPath $SourcePath -Destination $targetPath
}

function Resolve-BaselineCurrentPath {
    param([string]$PortableRoot, [string]$CurrentJson)
    if (-not [string]::IsNullOrWhiteSpace($CurrentJson)) {
        return Get-FullPath -Path $CurrentJson
    }
    if (-not [string]::IsNullOrWhiteSpace($PortableRoot)) {
        return Get-FullPath -Path (Join-Path $PortableRoot "state\current.json")
    }
    return ""
}

function Test-PackageSelected {
    param([Parameter(Mandatory = $true)][string]$PackageId, [string[]]$AllowedPackages)
    if ($null -eq $AllowedPackages -or $AllowedPackages.Count -eq 0) { return $true }
    foreach ($allowed in $AllowedPackages) {
        if ([string]::Equals($PackageId, $allowed, [System.StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

function Get-RuntimeVariant {
    param([Parameter(Mandatory = $true)][string]$Version)
    if ($Version -notmatch '^py\d+-(cu118|cu128)-v\d+$') {
        throw "RuntimeVersion must use py<python>-cu118|cu128-v<revision> format: $Version"
    }
    return $Matches[1]
}

function Get-RuntimeVariantPair {
    param([Parameter(Mandatory = $true)][string]$Version)
    $variant = Get-RuntimeVariant -Version $Version
    if ($variant -eq "cu128") { return @($Version, ($Version -replace '-cu128-', '-cu118-')) }
    return @($Version, ($Version -replace '-cu118-', '-cu128-'))
}

function Add-Requirement {
    param(
        [Parameter(Mandatory = $true)][System.Collections.IDictionary]$Requirements,
        [Parameter(Mandatory = $true)][string]$PackageId,
        [Parameter(Mandatory = $true)][string[]]$Versions
    )
    $candidateVersions = @($Versions | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
    if ($candidateVersions.Count -eq 0) { throw "No exact compatibility versions available for '$PackageId'." }
    if ($Requirements.Contains($PackageId)) {
        $existing = @($Requirements[$PackageId] | ForEach-Object { [string]$_ })
        $intersection = @($candidateVersions | Where-Object { $existing -contains $_ })
        if ($intersection.Count -eq 0) {
            throw "Generated requirement for '$PackageId' conflicts with manifest requirements."
        }
        $candidateVersions = $intersection
    }
    $Requirements[$PackageId] = @($candidateVersions | Select-Object -Unique)
}

$layeredRootPath = Get-FullPath -Path $LayeredReleaseRoot
Assert-RequiredPath -Path $layeredRootPath -Description "layered release root"
$packagesPath = Join-Path $layeredRootPath "packages"
Assert-RequiredPath -Path $packagesPath -Description "packages directory"

if ([string]::IsNullOrWhiteSpace($OutputRoot)) { $OutputRoot = $layeredRootPath }
$outputRootPath = Get-FullPath -Path $OutputRoot
Ensure-Directory -Path $outputRootPath
if ($Channel -ne "stable") { throw "Offline updates currently support only the stable channel." }

$baselinePackages = $null
$baselineCurrentPath = Resolve-BaselineCurrentPath -PortableRoot $BaselinePortableRoot -CurrentJson $BaselineCurrentJson
if (-not [string]::IsNullOrWhiteSpace($baselineCurrentPath)) {
    Assert-RequiredPath -Path $baselineCurrentPath -Description "baseline current.json"
    $baselinePackages = (Load-JsonFile -Path $baselineCurrentPath).packages
}

$packageEntries = New-Object System.Collections.Generic.List[object]
$releaseKind = "stable"
$notesUrl = ""
$runtimeVariant = ""
$minAppVersionResolved = ""
$maxAppVersionResolved = ""
$sourceManifest = $null

if ($UpdateKind -eq "application") {
    if ($ReleaseId -notmatch '^v\d+\.\d+\.\d+$') {
        throw "Application ReleaseId must use v<major>.<minor>.<patch> format: $ReleaseId"
    }
    $sourceManifestPath = Join-Path $layeredRootPath ("releases\{0}\manifest.json" -f $ReleaseId)
    Assert-RequiredPath -Path $sourceManifestPath -Description "manifest.json"
    $sourceManifest = Load-JsonFile -Path $sourceManifestPath
    if ($sourceManifest.releaseId -ne $ReleaseId) {
        throw "manifest.releaseId must match ReleaseId. manifest=$($sourceManifest.releaseId), expected=$ReleaseId"
    }
    if ($null -eq $sourceManifest.packages) { throw "manifest.packages is required." }
    $sourceReleaseKind = [string](Get-OptionalProperty -Object $sourceManifest -Name "releaseKind")
    if (-not [string]::IsNullOrWhiteSpace($sourceReleaseKind)) { $releaseKind = $sourceReleaseKind }
    $notesUrl = [string](Get-OptionalProperty -Object $sourceManifest -Name "notesUrl")
    $minAppVersionResolved = [string](Get-OptionalProperty -Object $sourceManifest -Name "minAppVersion")
    $maxAppVersionResolved = [string](Get-OptionalProperty -Object $sourceManifest -Name "maxAppVersion")
    if (-not [string]::IsNullOrWhiteSpace($MinAppVersion)) { $minAppVersionResolved = $MinAppVersion }
    if (-not [string]::IsNullOrWhiteSpace($MaxAppVersion)) { $maxAppVersionResolved = $MaxAppVersion }

    $sourcePackageIds = @($sourceManifest.packages.PSObject.Properties | ForEach-Object { [string]$_.Name })
    foreach ($requestedPackage in @($IncludePackages)) {
        if ([string]::IsNullOrWhiteSpace($requestedPackage)) { continue }
        if ($requestedPackage -eq "runtime") { throw "Use -UpdateKind runtime to build an independent runtime package." }
        if ($sourcePackageIds -notcontains $requestedPackage) {
            throw "Requested package '$requestedPackage' does not exist in release manifest '$ReleaseId'."
        }
    }

    foreach ($property in $sourceManifest.packages.PSObject.Properties) {
        $packageId = [string]$property.Name
        $packageVersion = [string]$property.Value.version
        if ([string]::IsNullOrWhiteSpace($packageId) -or [string]::IsNullOrWhiteSpace($packageVersion)) {
            throw "manifest package entry is missing package id or version"
        }
        if ($packageId -notin @("bootstrap", "update-agent", "shell", "app-core", "runtime", "models", "pretrained-models") -or
            $packageVersion -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$' -or $packageVersion -in @(".", "..")) {
            throw "manifest package entry contains unsupported package id or version: $packageId $packageVersion"
        }
        # Application packages leave runtime management independent by default,
        # including -Full. Runtime archives use -UpdateKind runtime instead.
        if ($packageId -eq "runtime") { continue }
        if (-not (Test-PackageSelected -PackageId $packageId -AllowedPackages $IncludePackages)) { continue }
        if (-not $Full -and $null -ne $baselinePackages) {
            $baselinePackage = $baselinePackages.PSObject.Properties[$packageId]
            if ($null -ne $baselinePackage -and [string]$baselinePackage.Value.version -eq $packageVersion) { continue }
        }

        $archivePath = Join-Path $packagesPath (Join-Path $packageId ("{0}.zip" -f $packageVersion))
        Assert-RequiredPath -Path $archivePath -Description "package archive $packageId/$packageVersion"
        $actualHash = Get-FileSha256 -Path $archivePath
        if (-not [string]::Equals($actualHash, [string]$property.Value.sha256, [System.StringComparison]::OrdinalIgnoreCase)) {
            throw "Package archive SHA-256 mismatch for '$packageId/$packageVersion': expected=$($property.Value.sha256), actual=$actualHash"
        }
        $packageEntries.Add([pscustomobject]@{
                packageId = $packageId
                version = $packageVersion
                url = "packages/$packageId/$packageVersion.zip"
                sha256 = $actualHash
                sizeBytes = [Int64](Get-Item -LiteralPath $archivePath).Length
                filePath = $archivePath
            }) | Out-Null
    }
    if ($packageEntries.Count -eq 0) { throw "No package archives selected for offline update package." }
} else {
    if ([string]::IsNullOrWhiteSpace($RuntimeVersion)) { throw "RuntimeVersion is required for runtime update packages." }
    $runtimeVariant = Get-RuntimeVariant -Version $RuntimeVersion
    if ([string]::IsNullOrWhiteSpace($MinAppVersion) -or $MinAppVersion -notmatch '^v?\d+\.\d+\.\d+$') {
        throw "MinAppVersion must use v<major>.<minor>.<patch> format."
    }
    if (-not [string]::IsNullOrWhiteSpace($MaxAppVersion) -and $MaxAppVersion -notmatch '^v?\d+\.\d+\.\d+$') {
        throw "MaxAppVersion must use v<major>.<minor>.<patch> format."
    }
    $minAppVersionResolved = $MinAppVersion
    $maxAppVersionResolved = $MaxAppVersion
    $expectedReleaseId = "runtime-$RuntimeVersion"
    if ([string]::IsNullOrWhiteSpace($ReleaseId)) { $ReleaseId = $expectedReleaseId }
    if ($ReleaseId -ne $expectedReleaseId) { throw "Runtime ReleaseId must be '$expectedReleaseId'." }
    $archivePath = Join-Path $packagesPath (Join-Path "runtime" ("{0}.zip" -f $RuntimeVersion))
    Assert-RequiredPath -Path $archivePath -Description "runtime package archive $RuntimeVersion"
    $packageEntries.Add([pscustomobject]@{
            packageId = "runtime"
            version = $RuntimeVersion
            url = "packages/runtime/$RuntimeVersion.zip"
            sha256 = Get-FileSha256 -Path $archivePath
            sizeBytes = [Int64](Get-Item -LiteralPath $archivePath).Length
            filePath = $archivePath
        }) | Out-Null
}

$manifest = [ordered]@{
    schemaVersion = 1
    releaseId = $ReleaseId
    channel = $Channel
    releaseKind = $releaseKind
    updateKind = $UpdateKind
    packages = [ordered]@{}
}
if (-not [string]::IsNullOrWhiteSpace($notesUrl)) { $manifest.notesUrl = $notesUrl }
if (-not [string]::IsNullOrWhiteSpace($minAppVersionResolved)) { $manifest.minAppVersion = $minAppVersionResolved }
if (-not [string]::IsNullOrWhiteSpace($maxAppVersionResolved)) { $manifest.maxAppVersion = $maxAppVersionResolved }
if ($UpdateKind -eq "runtime") { $manifest.runtimeVariant = $runtimeVariant }
foreach ($entry in $packageEntries) {
    $manifest.packages[$entry.packageId] = [ordered]@{
        version = $entry.version
        url = $entry.url
        sha256 = $entry.sha256
        sizeBytes = $entry.sizeBytes
    }
}

if ($UpdateKind -eq "application") {
    $requirements = [ordered]@{}
    $sourceRequirements = Get-OptionalProperty -Object $sourceManifest -Name "requirements"
    if ($null -ne $sourceRequirements) {
        foreach ($property in $sourceRequirements.PSObject.Properties) {
            Add-Requirement -Requirements $requirements -PackageId ([string]$property.Name) -Versions @($property.Value | ForEach-Object { [string]$_ })
        }
    }
    $includedIds = @($packageEntries | ForEach-Object { [string]$_.packageId })
    foreach ($property in $sourceManifest.packages.PSObject.Properties) {
        $packageId = [string]$property.Name
        if ($includedIds -contains $packageId) { continue }
        if ($packageId -eq "runtime") {
            Add-Requirement -Requirements $requirements -PackageId "runtime" -Versions (Get-RuntimeVariantPair -Version ([string]$property.Value.version))
            continue
        }
        # Even explicitly excluded changed components must already be at the
        # target version; accepting the baseline's older version would silently
        # create a combination the release manifest never declared compatible.
        $versions = @([string]$property.Value.version)
        Add-Requirement -Requirements $requirements -PackageId $packageId -Versions $versions
    }
    if ($requirements.Count -gt 0) { $manifest.requirements = $requirements }
}

foreach ($bound in @($minAppVersionResolved, $maxAppVersionResolved)) {
    if (-not [string]::IsNullOrWhiteSpace($bound) -and $bound -notmatch '^v?\d+\.\d+\.\d+$') {
        throw "Application compatibility bounds must use v<major>.<minor>.<patch> format."
    }
}
if (-not [string]::IsNullOrWhiteSpace($minAppVersionResolved) -and
    -not [string]::IsNullOrWhiteSpace($maxAppVersionResolved) -and
    [version]($minAppVersionResolved.TrimStart('v')) -gt [version]($maxAppVersionResolved.TrimStart('v'))) {
    throw "MinAppVersion cannot exceed MaxAppVersion."
}

$zipName = if ($UpdateKind -eq "runtime") { "NeoTTS-Runtime-$RuntimeVersion.zip" } else { "NeoTTS-Update-$ReleaseId.zip" }
$zipPath = Join-Path $outputRootPath $zipName
$tempZipPath = "$zipPath.tmp"
if (Test-Path -LiteralPath $zipPath) { throw "Output package already exists: $zipPath" }
if (Test-Path -LiteralPath $tempZipPath) { throw "Temporary output package already exists: $tempZipPath" }
$tempRoot = Join-Path $outputRootPath (".offline-update-{0}" -f ([System.Guid]::NewGuid().ToString("N")))
try {
    Ensure-Directory -Path $tempRoot
    $manifestRelativePath = "releases\$ReleaseId\manifest.json"
    $manifestPath = Join-Path $tempRoot $manifestRelativePath
    Write-Utf8NoBomFile -Path $manifestPath -Content ($manifest | ConvertTo-Json -Depth 30)
    $manifestSha256 = Get-FileSha256 -Path $manifestPath
    $latestPayload = [ordered]@{
        schemaVersion = 1
        channel = $Channel
        enableDevRelease = $false
        releaseId = $ReleaseId
        releaseKind = $releaseKind
        manifestUrl = "releases/$ReleaseId/manifest.json"
        manifestSha256 = $manifestSha256
        minBootstrapVersion = "0.0.0"
        publishedAt = (Get-Date).ToUniversalTime().ToString("o")
    }
    Write-Utf8NoBomFile -Path (Join-Path $tempRoot "channels\stable\latest.json") -Content ($latestPayload | ConvertTo-Json -Depth 20)
    foreach ($entry in $packageEntries) {
        Copy-ReleaseObject -SourcePath $entry.filePath -TargetRoot $tempRoot -RelativePath ("packages\{0}\{1}.zip" -f $entry.packageId, $entry.version)
        $copiedPath = Join-Path $tempRoot ("packages\{0}\{1}.zip" -f $entry.packageId, $entry.version)
        if ((Get-FileSha256 -Path $copiedPath) -ne $entry.sha256) { throw "Copied package checksum mismatch for $($entry.packageId)/$($entry.version)." }
    }
    $verifiedLatest = Load-JsonFile -Path (Join-Path $tempRoot "channels\stable\latest.json")
    $verifiedManifest = Load-JsonFile -Path $manifestPath
    if ($verifiedLatest.releaseId -ne $ReleaseId -or $verifiedManifest.releaseId -ne $ReleaseId -or
        $verifiedLatest.manifestSha256 -ne (Get-FileSha256 -Path $manifestPath) -or
        $verifiedManifest.updateKind -ne $UpdateKind -or @($verifiedManifest.packages.PSObject.Properties).Count -ne $packageEntries.Count) {
        throw "Generated offline release metadata failed consistency validation."
    }

    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::Open($tempZipPath, [System.IO.Compression.ZipArchiveMode]::Create)
    try {
        $tempRootPrefix = $tempRoot.TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar) + [System.IO.Path]::DirectorySeparatorChar
        Get-ChildItem -LiteralPath $tempRoot -Recurse -File | ForEach-Object {
            $fullName = [System.IO.Path]::GetFullPath($_.FullName)
            $relativePath = $fullName.Substring($tempRootPrefix.Length).Replace('\', '/')
            [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                $archive,
                $_.FullName,
                $relativePath,
                $(if ([System.IO.Path]::GetExtension($_.FullName).Equals(".zip", [System.StringComparison]::OrdinalIgnoreCase)) {
                    [System.IO.Compression.CompressionLevel]::NoCompression
                } else {
                    [System.IO.Compression.CompressionLevel]::Optimal
                })
            ) | Out-Null
        }
    } finally {
        $archive.Dispose()
    }
    Move-Item -LiteralPath $tempZipPath -Destination $zipPath
} finally {
    $resolvedTempRoot = Get-FullPath -Path $tempRoot
    $resolvedOutputPrefix = $outputRootPath.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
    if (-not $resolvedTempRoot.StartsWith($resolvedOutputPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to clean temporary path outside output root: $resolvedTempRoot"
    }
    if (Test-Path -LiteralPath $tempRoot) { Remove-Item -LiteralPath $tempRoot -Recurse -Force }
    if (Test-Path -LiteralPath $tempZipPath) { Remove-Item -LiteralPath $tempZipPath -Force }
}

Write-Host "[build-offline-update-package] Created $zipPath ($UpdateKind, $Distribution, $ReleaseId)."
