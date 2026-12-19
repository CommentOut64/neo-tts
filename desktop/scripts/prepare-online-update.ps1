param(
    [Parameter(Mandatory = $true)][string]$LayeredReleaseRoot,
    [Parameter(Mandatory = $true)][string]$ReleaseId,
    [string]$OutputRoot,
    [string]$Channel = "stable",
    [string]$MinBootstrapVersion
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Write-JsonFile([string]$Path, [object]$Value) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Path) | Out-Null
    [System.IO.File]::WriteAllText($Path, ($Value | ConvertTo-Json -Depth 30), (New-Object System.Text.UTF8Encoding($false)))
}

function Get-OptionalProperty([object]$Object, [string]$Name) {
    $property = $Object.PSObject.Properties[$Name]
    if ($null -ne $property) { return $property.Value }
    return $null
}

function Assert-Segment([string]$Value) {
    if ($Value -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$' -or $Value.EndsWith('.')) {
        throw "Invalid update path segment: $Value"
    }
}

function Get-Sha256([string]$Path) {
    $algorithm = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        try { return ([System.BitConverter]::ToString($algorithm.ComputeHash($stream))).Replace('-', '').ToLowerInvariant() }
        finally { $stream.Dispose() }
    } finally { $algorithm.Dispose() }
}

if ($ReleaseId -notmatch '^v\d+\.\d+\.\d+$') { throw "Online release requires a stable v<major>.<minor>.<patch> ReleaseId." }
if ($Channel -ne 'stable') { throw "Online publication currently supports only the stable channel." }
$sourceRoot = [System.IO.Path]::GetFullPath($LayeredReleaseRoot)
if ([string]::IsNullOrWhiteSpace($OutputRoot)) { $OutputRoot = Join-Path $sourceRoot 'online' }
$outputPath = [System.IO.Path]::GetFullPath($OutputRoot)
if (Test-Path -LiteralPath $outputPath) { throw "Refusing to overwrite an existing online snapshot: $outputPath" }
if ($sourceRoot.StartsWith($outputPath.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase) -or $sourceRoot -eq $outputPath) {
    throw "Online output cannot contain the source release."
}
$desktopRoot = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($MinBootstrapVersion)) {
    $MinBootstrapVersion = [string](Get-Content -Raw -LiteralPath (Join-Path $desktopRoot 'package.json') | ConvertFrom-Json).version
}
if ($MinBootstrapVersion -notmatch '^\d+\.\d+\.\d+$') { throw "Invalid MinBootstrapVersion." }
$manifestPath = Join-Path $sourceRoot "releases\$ReleaseId\manifest.json"
$source = Get-Content -Raw -LiteralPath $manifestPath | ConvertFrom-Json
if ($source.schemaVersion -ne 1 -or $source.releaseId -ne $ReleaseId -or $source.channel -ne $Channel) { throw 'Source release metadata does not match publication.' }
$sourceKind = [string](Get-OptionalProperty $source 'updateKind')
if ($sourceKind -ne '' -and $sourceKind -ne 'application') { throw 'Online runtime publication is disabled.' }
$manifest = [ordered]@{
    schemaVersion = 1
    updateKind = 'application'
    releaseId = $ReleaseId
    channel = $Channel
    releaseKind = 'stable'
    packages = [ordered]@{}
}
foreach ($name in @('minAppVersion', 'maxAppVersion')) {
    $value = Get-OptionalProperty $source $name
    if (-not [string]::IsNullOrWhiteSpace([string]$value)) {
        if ([string]$value -notmatch '^v?\d+\.\d+\.\d+$') { throw "Invalid application compatibility bound: $name" }
        $manifest[$name] = $value
    }
}
if ($manifest.Contains('minAppVersion') -and $manifest.Contains('maxAppVersion') -and
    [version](([string]$manifest.minAppVersion).TrimStart('v')) -gt [version](([string]$manifest.maxAppVersion).TrimStart('v'))) {
    throw 'minAppVersion exceeds maxAppVersion.'
}
$requirements = [ordered]@{}
$sourceRequirements = Get-OptionalProperty $source 'requirements'
if ($null -ne $sourceRequirements) {
    foreach ($property in $sourceRequirements.PSObject.Properties) {
        Assert-Segment $property.Name
        $requirements[$property.Name] = @($property.Value | ForEach-Object { Assert-Segment ([string]$_); [string]$_ })
        if ($requirements[$property.Name].Count -eq 0) { throw 'Empty component requirement.' }
    }
}
$runtime = Get-OptionalProperty $source.packages 'runtime'
if ($null -ne $runtime) {
    $runtimeVersion = [string]$runtime.version
    if ($runtimeVersion -notmatch '^py\d+-(cu118|cu128)-v\d+$') { throw 'Unsupported runtime version.' }
    if ($requirements.Contains('runtime')) { throw 'runtime is both provided and required in source manifest.' }
    $requirements['runtime'] = @($runtimeVersion, $(if ($runtimeVersion.Contains('-cu118-')) { $runtimeVersion.Replace('-cu118-', '-cu128-') } else { $runtimeVersion.Replace('-cu128-', '-cu118-') }))
} elseif (-not $requirements.Contains('runtime')) {
    throw 'Online application publication must declare its required runtime version.'
}
foreach ($version in $requirements['runtime']) {
    if ($version -notmatch '^py\d+-(cu118|cu128)-v\d+$') { throw 'Unsupported required runtime version.' }
}

$parent = Split-Path -Parent $outputPath
New-Item -ItemType Directory -Force -Path $parent | Out-Null
$temporary = Join-Path $parent ('.online-' + [Guid]::NewGuid().ToString('N'))
try {
    New-Item -ItemType Directory -Path $temporary | Out-Null
    $notesUrl = [string](Get-OptionalProperty $source 'notesUrl')
    if (-not [string]::IsNullOrWhiteSpace($notesUrl)) {
        $notesUri = [System.Uri]$notesUrl
        if ($notesUri.IsAbsoluteUri) {
            if ($notesUri.Scheme -ne 'https') { throw 'Release notes URL must use HTTPS.' }
            $manifest.notesUrl = $notesUrl
        } else {
            if ($notesUrl -notmatch '^release-notes/[A-Za-z0-9][A-Za-z0-9._-]*\.md$') { throw 'Relative notes URL must name a Markdown file in release-notes/.' }
            $sourceNotes = Join-Path $sourceRoot $notesUrl
            $targetNotesRelative = "releases/$ReleaseId/release-notes/" + [System.IO.Path]::GetFileName($notesUrl)
            $targetNotes = Join-Path $temporary $targetNotesRelative
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $targetNotes) | Out-Null
            Copy-Item -LiteralPath $sourceNotes -Destination $targetNotes
            # UI links need an absolute URL; the update service owns this public root.
            $service = Get-Content -Raw -LiteralPath (Join-Path $desktopRoot 'packaging/update-service.json') | ConvertFrom-Json
            $serviceBase = [System.Uri]([string]$service.baseUrl)
            if (-not $serviceBase.IsAbsoluteUri -or $serviceBase.Scheme -ne 'https') { throw 'Release notes require an HTTPS update service baseUrl.' }
            $manifest.notesUrl = [string]$service.baseUrl.TrimEnd('/') + '/' + $targetNotesRelative
        }
    }
    foreach ($property in $source.packages.PSObject.Properties) {
        $packageId = [string]$property.Name
        if ($packageId -eq 'runtime') { continue }
        if ($packageId -notin @('bootstrap', 'update-agent', 'shell', 'app-core', 'models', 'pretrained-models')) { throw "Unsupported package: $packageId" }
        if ($requirements.Contains($packageId)) { throw "Package is both provided and required: $packageId" }
        $version = [string]$property.Value.version
        Assert-Segment $version
        $expectedHash = [string]$property.Value.sha256
        if ($expectedHash -notmatch '^[a-fA-F0-9]{64}$') { throw "Invalid SHA-256 for $packageId" }
        $archivePath = Join-Path $sourceRoot "packages\$packageId\$version.zip"
        if ((Get-Sha256 $archivePath) -ne $expectedHash) { throw "Package SHA-256 mismatch: $packageId" }
        $relative = "releases/$ReleaseId/packages/$packageId/$version.zip"
        $destination = Join-Path $temporary $relative
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destination) | Out-Null
        Copy-Item -LiteralPath $archivePath -Destination $destination
        $copiedHash = Get-Sha256 $destination
        if ($copiedHash -ne $expectedHash) { throw "Copied package SHA-256 mismatch: $packageId" }
        $manifest.packages[$packageId] = [ordered]@{
            version = $version
            url = $relative
            sha256 = $copiedHash
            sizeBytes = [Int64](Get-Item -LiteralPath $destination).Length
        }
    }
    if ($manifest.packages.Count -eq 0) { throw 'Online application snapshot contains no packages.' }
    foreach ($required in $requirements.Keys) {
        if ($required -notin @('bootstrap', 'update-agent', 'shell', 'app-core', 'runtime', 'models', 'pretrained-models')) { throw "Unsupported requirement: $required" }
    }
    $manifest.requirements = $requirements
    $manifestRelativePath = "releases/$ReleaseId/manifest.json"
    $targetManifest = Join-Path $temporary $manifestRelativePath
    Write-JsonFile $targetManifest $manifest
    $latest = [ordered]@{
        schemaVersion = 1
        channel = $Channel
        enableDevRelease = $false
        updateKind = 'application'
        releaseId = $ReleaseId
        releaseKind = 'stable'
        manifestUrl = $manifestRelativePath
        manifestSha256 = Get-Sha256 $targetManifest
        minBootstrapVersion = $MinBootstrapVersion
        publishedAt = (Get-Date).ToUniversalTime().ToString('o')
    }
    Write-JsonFile (Join-Path $temporary "channels/$Channel/latest.json") $latest
    [System.IO.Directory]::Move($temporary, $outputPath)
} finally {
    $resolvedTemporary = [System.IO.Path]::GetFullPath($temporary)
    $resolvedParent = [System.IO.Path]::GetFullPath($parent).TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
    if (-not $resolvedTemporary.StartsWith($resolvedParent, [System.StringComparison]::OrdinalIgnoreCase)) { throw 'Temporary path escaped output parent.' }
    if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Recurse -Force }
}
Write-Host "[prepare-online-update] Immutable online snapshot: $outputPath"
