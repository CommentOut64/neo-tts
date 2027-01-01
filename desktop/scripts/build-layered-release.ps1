param(
    [ValidateSet("default")]
    [string]$Profile = "default",

    [ValidateSet("portable", "installed")]
    [string]$Distribution = "portable",

    [string]$Channel = "stable",

    [string]$ReleaseId,

    [string]$RuntimeVersionOverride,

    [string]$StageRoot,

    [string]$ReleaseRoot,

    [string]$WinUnpackedRoot,

    [string]$BootstrapDistRoot,

    [string]$BaseUrl,

    [string]$NotesUrl,

    [string]$SevenZipPath = "C:\Program Files\7-Zip\7z.exe",

    [ValidateRange(0, 9)]
    [int]$ZipCompressionLevel = 1,

    [switch]$KeepExistingPackages,

    [switch]$SkipStageRuntime,

    [switch]$SkipBootstrapBuild,

    [switch]$SkipShellBuild,

    [switch]$SkipRuntimePackage,

    [switch]$SkipModelsPackage,

    [switch]$SkipPretrainedModelsPackage,

    [switch]$Offline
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

function Assert-PathWithinRoot {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,

        [Parameter(Mandatory = $true)]
        [string]$Root
    )

    $fullPath = Get-FullPath -Path $Path
    $fullRoot = Get-FullPath -Path $Root
    if (-not $fullPath.StartsWith($fullRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to operate outside root '$fullRoot': $fullPath"
    }
}

function Ensure-Directory {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    New-Item -ItemType Directory -Force -Path $Path | Out-Null
}

function Remove-PathIfExists {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,

        [Parameter(Mandatory = $true)]
        [string]$AllowedRoot
    )

    Assert-PathWithinRoot -Path $Path -Root $AllowedRoot
    if (Test-Path -LiteralPath $Path) {
        Remove-Item -LiteralPath $Path -Recurse -Force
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

function Resolve-SevenZipPath {
    param(
        [Parameter()]
        [AllowEmptyString()]
        [string]$ConfiguredPath
    )

    $candidates = New-Object System.Collections.Generic.List[string]
    if (-not [string]::IsNullOrWhiteSpace($ConfiguredPath)) {
        $candidates.Add($ConfiguredPath) | Out-Null
    }
    $candidates.Add("C:\Program Files\7-Zip\7z.exe") | Out-Null

    $pathCommand = Get-Command "7z.exe" -ErrorAction SilentlyContinue
    if ($pathCommand) {
        $candidates.Add($pathCommand.Source) | Out-Null
    }

    foreach ($candidate in ($candidates | Select-Object -Unique)) {
        if (Test-Path -LiteralPath $candidate) {
            return (Get-Item -LiteralPath $candidate).FullName
        }
    }

    throw "7-Zip executable not found. Install 7-Zip or pass -SevenZipPath."
}

function New-ZipArchiveWithSevenZip {
    param(
        [Parameter(Mandatory = $true)]
        [string]$SourceDirectory,

        [Parameter(Mandatory = $true)]
        [string]$ArchivePath,

        [Parameter(Mandatory = $true)]
        [string]$SevenZipExe,

        [ValidateRange(0, 9)]
        [int]$CompressionLevel = 1
    )

    if (-not (Test-Path -LiteralPath $SourceDirectory)) {
        throw "Zip source directory missing: $SourceDirectory"
    }

    Ensure-Directory -Path (Split-Path -Parent $ArchivePath)
    if (Test-Path -LiteralPath $ArchivePath) {
        Remove-Item -LiteralPath $ArchivePath -Force
    }

    Push-Location $SourceDirectory
    try {
        & $SevenZipExe "a" "-tzip" "-mx$CompressionLevel" "-mmt=on" $ArchivePath ".\*" "-r" | Out-Host
        if ($LASTEXITCODE -ne 0) {
            throw "7-Zip failed with exit code $LASTEXITCODE."
        }
    }
    finally {
        Pop-Location
    }

    if (-not (Test-Path -LiteralPath $ArchivePath)) {
        throw "Zip archive was not created: $ArchivePath"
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

function Invoke-NativeStep {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Label,

        [Parameter(Mandatory = $true)]
        [string]$WorkingDirectory,

        [Parameter(Mandatory = $true)]
        [string]$FilePath,

        [string[]]$Arguments = @()
    )

    Write-Host "[build-layered-release] $Label"
    Push-Location $WorkingDirectory
    try {
        & $FilePath @Arguments | Out-Host
        if ($LASTEXITCODE -ne 0) {
            throw "$Label failed with exit code $LASTEXITCODE."
        }
    }
    finally {
        Pop-Location
    }
}

function Get-NormalizedReleaseId {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Value
    )

    $trimmed = $Value.Trim()
    if ([string]::IsNullOrWhiteSpace($trimmed)) {
        throw "ReleaseId cannot be empty."
    }
    if ($trimmed.StartsWith("v", [System.StringComparison]::OrdinalIgnoreCase)) {
        return $trimmed
    }
    return "v$trimmed"
}

function Get-ReleaseKind {
    param(
        [Parameter(Mandatory = $true)]
        [string]$ResolvedReleaseId
    )

    if ($ResolvedReleaseId -match "-dev\d+$") {
        return "dev"
    }
    return "stable"
}

function Copy-DirectoryContents {
    param(
        [Parameter(Mandatory = $true)]
        [string]$SourcePath,

        [Parameter(Mandatory = $true)]
        [string]$DestinationPath
    )

    if (-not (Test-Path -LiteralPath $SourcePath)) {
        throw "Missing package source directory: $SourcePath"
    }

    Ensure-Directory -Path $DestinationPath
    Get-ChildItem -LiteralPath $SourcePath -Force | ForEach-Object {
        Copy-LayeredWorkspaceItem -SourcePath $_.FullName -DestinationPath (Join-Path $DestinationPath $_.Name)
    }
}

function Copy-RuntimeSourcePackage {
    param(
        [Parameter(Mandatory = $true)]
        [string]$SourcePath,

        [Parameter(Mandatory = $true)]
        [string]$DestinationPath
    )

    if (-not (Test-Path -LiteralPath $SourcePath)) {
        throw "Runtime source package prerequisite missing: $SourcePath"
    }
    if (Test-Path -LiteralPath $DestinationPath) {
        Remove-Item -LiteralPath $DestinationPath -Recurse -Force
    }
    Ensure-Directory -Path $DestinationPath
    $sourceFull = (Get-Item -LiteralPath $SourcePath).FullName
    Get-ChildItem -LiteralPath $SourcePath -Recurse -File -Force | Where-Object {
        $_.Extension -notin @(".pyc", ".pyo") -and $_.FullName -notmatch "\\__pycache__(\\|$)"
    } | ForEach-Object {
        $relative = $_.FullName.Substring($sourceFull.Length).TrimStart('\')
        $target = Join-Path $DestinationPath $relative
        Ensure-Directory -Path (Split-Path -Parent $target)
        Copy-Item -LiteralPath $_.FullName -Destination $target -Force
    }
}

function Copy-LayeredWorkspaceItem {
    param(
        [Parameter(Mandatory = $true)]
        [string]$SourcePath,

        [Parameter(Mandatory = $true)]
        [string]$DestinationPath
    )

    $sourceItem = Get-Item -LiteralPath $SourcePath
    if ($sourceItem.PSIsContainer) {
        Ensure-Directory -Path $DestinationPath
        foreach ($entry in (Get-ChildItem -LiteralPath $SourcePath -Force)) {
            Copy-LayeredWorkspaceItem -SourcePath $entry.FullName -DestinationPath (Join-Path $DestinationPath $entry.Name)
        }
        return
    }

    Ensure-Directory -Path (Split-Path -Parent $DestinationPath)
    if (Test-Path -LiteralPath $DestinationPath) {
        Remove-Item -LiteralPath $DestinationPath -Force
    }

    try {
        New-Item -ItemType HardLink -Path $DestinationPath -Target $SourcePath | Out-Null
    }
    catch {
        throw "Layered release hard link failed from '$SourcePath' to '$DestinationPath': $($_.Exception.Message)"
    }
}

function Copy-ShellPayload {
    param(
        [Parameter(Mandatory = $true)]
        [string]$SourceRoot,

        [Parameter(Mandatory = $true)]
        [string]$DestinationRoot
    )

    if (-not (Test-Path -LiteralPath (Join-Path $SourceRoot "NeoTTSApp.exe"))) {
        throw "Shell package prerequisite missing: $(Join-Path $SourceRoot 'NeoTTSApp.exe')"
    }

    Ensure-Directory -Path $DestinationRoot

    foreach ($entry in (Get-ChildItem -LiteralPath $SourceRoot -Force)) {
        if ($entry.Name -in @("NeoTTS.exe", "NeoTTSUpdateAgent.exe", "使用教程.txt", "manifest-lock.json")) {
            continue
        }

        if ($entry.PSIsContainer -and $entry.Name -eq "resources") {
            $resourcesDestination = Join-Path $DestinationRoot "resources"
            Ensure-Directory -Path $resourcesDestination
            foreach ($resourceEntry in (Get-ChildItem -LiteralPath $entry.FullName -Force)) {
                if ($resourceEntry.Name -eq "app-runtime") {
                    continue
                }
                Copy-LayeredWorkspaceItem -SourcePath $resourceEntry.FullName -DestinationPath (Join-Path $resourcesDestination $resourceEntry.Name)
            }
            continue
        }

        Copy-LayeredWorkspaceItem -SourcePath $entry.FullName -DestinationPath (Join-Path $DestinationRoot $entry.Name)
    }
}

function New-PackageArchive {
    param(
        [Parameter(Mandatory = $true)]
        [string]$PackageId,

        [Parameter(Mandatory = $true)]
        [string]$Version,

        [Parameter(Mandatory = $true)]
        [scriptblock]$Populate
    )

    $packageOutputRoot = Join-Path $packagesRoot $PackageId
    Ensure-Directory -Path $packageOutputRoot
    $archivePath = Join-Path $packageOutputRoot ("{0}.zip" -f $Version)
    $fingerprintPath = "$archivePath.fingerprint"
    $workspaceRoot = Join-Path $temporaryRoot $PackageId
    Remove-PathIfExists -Path $workspaceRoot -AllowedRoot $temporaryRoot
    Ensure-Directory -Path $workspaceRoot

    & $Populate $workspaceRoot

    if ((Get-ChildItem -LiteralPath $workspaceRoot -Force | Measure-Object).Count -eq 0) {
        throw "Package '$PackageId' produced no files."
    }

    $cacheHelper = Join-Path $PSScriptRoot "build_cache.py"
    $venvPython = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) ".venv\Scripts\python.exe"
    $pythonExe = if (Test-Path -LiteralPath $venvPython) { $venvPython } else {
        $pythonCmd = Get-Command "python" -ErrorAction SilentlyContinue
        if ($null -ne $pythonCmd) { $pythonCmd.Source } else { $null }
    }
    $currentContentFingerprint = ""
    if (-not [string]::IsNullOrWhiteSpace($pythonExe) -and (Test-Path -LiteralPath $cacheHelper)) {
        $digest = (& $pythonExe $cacheHelper "fingerprint" "--path" $workspaceRoot 2>$null | Select-Object -Last 1)
        if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace([string]$digest)) {
            $currentContentFingerprint = ([string]$digest).Trim()
        }
    }

    $canReuseArchive = $false
    if ($KeepExistingPackages -and (Test-Path -LiteralPath $archivePath)) {
        if (-not [string]::IsNullOrWhiteSpace($currentContentFingerprint) -and (Test-Path -LiteralPath $fingerprintPath)) {
            $savedFingerprint = (Get-Content -Raw -LiteralPath $fingerprintPath).Trim()
            if ($savedFingerprint -eq $currentContentFingerprint) {
                $canReuseArchive = $true
            }
        }
    }

    if ($canReuseArchive) {
        Write-Host "[build-layered-release] Reusing existing package archive: $archivePath"
    }
    else {
        if (Test-Path -LiteralPath $archivePath) {
            Remove-Item -LiteralPath $archivePath -Force
        }

        New-ZipArchiveWithSevenZip -SourceDirectory $workspaceRoot `
            -ArchivePath $archivePath `
            -SevenZipExe $sevenZipExe `
            -CompressionLevel $ZipCompressionLevel

        if (-not [string]::IsNullOrWhiteSpace($currentContentFingerprint)) {
            Write-Utf8File -Path $fingerprintPath -Content $currentContentFingerprint
        }
    }

    if (-not (Test-Path -LiteralPath $archivePath)) {
        throw "Failed to create package archive: $archivePath"
    }

    $archiveInfo = Get-Item -LiteralPath $archivePath
    return [ordered]@{
        packageId = $PackageId
        version   = $Version
        filePath  = $archivePath
        url       = ("{0}/packages/{1}/{2}.zip" -f $baseUrlResolved.TrimEnd("/"), $PackageId, $Version)
        sha256    = Get-FileSha256 -Path $archivePath
        sizeBytes = [Int64]$archiveInfo.Length
    }
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$desktopRoot = Split-Path -Parent $scriptDir
$projectRoot = Split-Path -Parent $desktopRoot
$frontendRoot = Join-Path $projectRoot "frontend"
$launcherRoot = Join-Path $projectRoot "launcher"
$releaseRootBase = Join-Path $desktopRoot "release"
$stageRuntimeScript = Join-Path $scriptDir "stage-runtime.ps1"
$writeUpdateManifestScript = Join-Path $scriptDir "write-update-manifest.ps1"
$buildBootstrapScript = Join-Path $launcherRoot "build-bootstrap.ps1"
$policyPath = Join-Path $desktopRoot "packaging\update-package-policy.json"
$updateServicePath = Join-Path $desktopRoot "packaging\update-service.json"
$profilePath = Join-Path $desktopRoot ("packaging\profiles\{0}.v1.json" -f $Profile)
$packageJsonPath = Join-Path $desktopRoot "package.json"
$frontendDistPath = Join-Path $frontendRoot "dist"
$desktopDistPath = Join-Path $desktopRoot "dist"

foreach ($requiredPath in @($stageRuntimeScript, $writeUpdateManifestScript, $buildBootstrapScript, $policyPath, $updateServicePath, $profilePath, $packageJsonPath)) {
    if (-not (Test-Path -LiteralPath $requiredPath)) {
        throw "Layered release prerequisite missing: $requiredPath"
    }
}

$desktopPackage = Load-JsonFile -Path $packageJsonPath
$profileConfig = Load-JsonFile -Path $profilePath
$policyConfig = Load-JsonFile -Path $policyPath
$packageVersion = [string]$desktopPackage.version
if ([string]::IsNullOrWhiteSpace($packageVersion)) {
    throw "desktop/package.json version is required."
}

if ([string]::IsNullOrWhiteSpace($ReleaseId)) {
    $ReleaseId = $packageVersion
}
$releaseIdResolved = Get-NormalizedReleaseId -Value $ReleaseId
$releaseKind = Get-ReleaseKind -ResolvedReleaseId $releaseIdResolved

if ([string]::IsNullOrWhiteSpace($ReleaseRoot)) {
    $ReleaseRoot = Join-Path $releaseRootBase $packageVersion
}
if ([string]::IsNullOrWhiteSpace($StageRoot)) {
    $StageRoot = Join-Path $desktopRoot ".stage"
}
if ([string]::IsNullOrWhiteSpace($WinUnpackedRoot)) {
    $WinUnpackedRoot = Join-Path $ReleaseRoot "win-unpacked"
}
if ([string]::IsNullOrWhiteSpace($BootstrapDistRoot)) {
    $BootstrapDistRoot = Join-Path $launcherRoot "dist"
}

$releaseRootPath = Get-FullPath -Path $ReleaseRoot
$stageRootPath = Get-FullPath -Path $StageRoot
$winUnpackedRootPath = Get-FullPath -Path $WinUnpackedRoot
$bootstrapDistRootPath = Get-FullPath -Path $BootstrapDistRoot
Assert-PathWithinRoot -Path $releaseRootPath -Root $releaseRootBase
Assert-PathWithinRoot -Path $stageRootPath -Root $desktopRoot
Assert-PathWithinRoot -Path $winUnpackedRootPath -Root $releaseRootPath
Assert-PathWithinRoot -Path $bootstrapDistRootPath -Root $launcherRoot

if ([string]::IsNullOrWhiteSpace($BaseUrl)) {
    $BaseUrl = [string](Load-JsonFile -Path $updateServicePath).baseUrl
}
if ([string]::IsNullOrWhiteSpace($BaseUrl)) {
    throw "An update BaseUrl is required in update-service.json or -BaseUrl."
}
$baseUrlResolved = $BaseUrl.TrimEnd("/")
$parsedBaseUrl = [System.Uri]$baseUrlResolved
if (-not $parsedBaseUrl.IsAbsoluteUri -or $parsedBaseUrl.Scheme -ne 'https') {
    throw "Online package BaseUrl must be an absolute HTTPS URL."
}

if ([string]::IsNullOrWhiteSpace($NotesUrl)) {
    $notesUrlTemplate = [string]$policyConfig.notesUrlTemplate
    if (-not [string]::IsNullOrWhiteSpace($notesUrlTemplate)) {
        $NotesUrl = $notesUrlTemplate.Replace("{releaseId}", $releaseIdResolved)
    }
}

$includePackagesConfig = $policyConfig.includePackages
$includeRuntimePackage = [bool]($includePackagesConfig.runtime)
$includeModelsPackage = [bool]($includePackagesConfig.models)
$includePretrainedModelsPackage = [bool]($includePackagesConfig.'pretrained-models')
if ($SkipRuntimePackage) {
    $includeRuntimePackage = $false
}
if ($SkipModelsPackage) {
    $includeModelsPackage = $false
}
if ($SkipPretrainedModelsPackage) {
    $includePretrainedModelsPackage = $false
}

if (-not $SkipStageRuntime) {
    $stageRuntimeArgs = @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", $stageRuntimeScript,
        "-Profile", $Profile,
        "-Flavor", $Distribution,
        "-StageRoot", $stageRootPath
    )
    if ($Offline) {
        $stageRuntimeArgs += "-Offline"
    }
    Invoke-NativeStep -Label "Stage runtime for layered release" `
        -WorkingDirectory $desktopRoot `
        -FilePath "powershell.exe" `
        -Arguments $stageRuntimeArgs
}

if (-not $SkipBootstrapBuild) {
    Invoke-NativeStep -Label "Build bootstrap executables" `
        -WorkingDirectory $projectRoot `
        -FilePath "powershell.exe" `
        -Arguments @(
            "-NoProfile",
            "-ExecutionPolicy", "Bypass",
            "-File", $buildBootstrapScript
        )
}

if (-not $SkipShellBuild) {
    Invoke-NativeStep -Label "Build frontend for layered release" `
        -WorkingDirectory $frontendRoot `
        -FilePath "npm.cmd" `
        -Arguments @("run", "build")
    Invoke-NativeStep -Label "Build desktop TypeScript for layered release" `
        -WorkingDirectory $desktopRoot `
        -FilePath "npm.cmd" `
        -Arguments @("run", "build")
    Invoke-NativeStep -Label "Build Windows dir artifact for layered release" `
        -WorkingDirectory $desktopRoot `
        -FilePath "npm.cmd" `
        -Arguments @("run", "package:builder")
}

$launcherBootstrapExe = Join-Path $bootstrapDistRootPath "NeoTTS.exe"
$launcherUpdateAgentExe = Join-Path $bootstrapDistRootPath "NeoTTSUpdateAgent.exe"
$shellExe = Join-Path $winUnpackedRootPath "NeoTTSApp.exe"
$appRuntimeRoot = Join-Path $stageRootPath "app-runtime"
$appCoreRoot = $appRuntimeRoot
$runtimeRoot = Join-Path $appRuntimeRoot "runtime"
$modelsRoot = Join-Path $appRuntimeRoot "models"
$pretrainedModelsRoot = Join-Path $appRuntimeRoot "pretrained_models"
$manifestPath = Join-Path (Join-Path (Join-Path $releaseRootPath "releases") $releaseIdResolved) "manifest.json"
$packagesRoot = Join-Path $releaseRootPath "packages"
$temporaryRoot = Join-Path $releaseRootPath ".layered-temp"

# Also validate reused staging inputs before generating any component archive.
& (Join-Path $runtimeRoot "python/python.exe") (Join-Path $PSScriptRoot "stage-language-resources.py") --python-root (Join-Path $runtimeRoot "python") --app-root $appRuntimeRoot --verify-only
if ($LASTEXITCODE -ne 0) {
    throw "Layered release language resources are incomplete."
}

foreach ($requiredPath in @(
        $launcherBootstrapExe,
        $launcherUpdateAgentExe,
        $shellExe,
        (Join-Path $appCoreRoot "backend"),
        (Join-Path $appCoreRoot "frontend-dist"),
        (Join-Path $appCoreRoot "config"),
        (Join-Path $appCoreRoot "GPT_SoVITS"),
        (Join-Path $appCoreRoot "tools")
    )) {
    if (-not (Test-Path -LiteralPath $requiredPath)) {
        throw "Layered release prerequisite missing: $requiredPath"
    }
}
if ($includeRuntimePackage -and -not (Test-Path -LiteralPath $runtimeRoot)) {
    throw "Layered release prerequisite missing: $runtimeRoot"
}
if ($includeModelsPackage -and -not (Test-Path -LiteralPath $modelsRoot)) {
    throw "Layered release prerequisite missing: $modelsRoot"
}
if ($includePretrainedModelsPackage -and -not (Test-Path -LiteralPath $pretrainedModelsRoot)) {
    throw "Layered release prerequisite missing: $pretrainedModelsRoot"
}

$sevenZipExe = Resolve-SevenZipPath -ConfiguredPath $SevenZipPath
Ensure-Directory -Path $releaseRootPath
if (-not $KeepExistingPackages) {
    Remove-PathIfExists -Path $packagesRoot -AllowedRoot $releaseRootPath
}
Remove-PathIfExists -Path (Split-Path -Parent $manifestPath) -AllowedRoot $releaseRootPath
Remove-PathIfExists -Path $temporaryRoot -AllowedRoot $releaseRootPath
Ensure-Directory -Path $packagesRoot
Ensure-Directory -Path $temporaryRoot

$runtimeVersion = if ([string]::IsNullOrWhiteSpace($RuntimeVersionOverride)) {
    [string]$profileConfig.layeredPackages.runtimeVersion
}
else {
    $RuntimeVersionOverride
}
$modelsVersion = [string]$profileConfig.layeredPackages.modelsVersion
$pretrainedModelsVersion = [string]$profileConfig.layeredPackages.pretrainedModelsVersion
if ($includeRuntimePackage -and [string]::IsNullOrWhiteSpace($runtimeVersion)) {
    throw "Profile '$Profile' must declare layeredPackages.runtimeVersion."
}
if ($includeModelsPackage -and [string]::IsNullOrWhiteSpace($modelsVersion)) {
    throw "Profile '$Profile' must declare layeredPackages.modelsVersion."
}
if ($includePretrainedModelsPackage -and [string]::IsNullOrWhiteSpace($pretrainedModelsVersion)) {
    throw "Profile '$Profile' must declare layeredPackages.pretrainedModelsVersion."
}

$packageEntries = New-Object System.Collections.Generic.List[object]
try {
    $packageEntries.Add((New-PackageArchive -PackageId "bootstrap" -Version $packageVersion -Populate {
                param($workspaceRoot)
                Copy-LayeredWorkspaceItem -SourcePath $launcherBootstrapExe -DestinationPath (Join-Path $workspaceRoot "NeoTTS.exe")
            })) | Out-Null
    $packageEntries.Add((New-PackageArchive -PackageId "update-agent" -Version $packageVersion -Populate {
                param($workspaceRoot)
                Copy-LayeredWorkspaceItem -SourcePath $launcherUpdateAgentExe -DestinationPath (Join-Path $workspaceRoot "NeoTTSUpdateAgent.exe")
            })) | Out-Null
    $packageEntries.Add((New-PackageArchive -PackageId "shell" -Version $releaseIdResolved -Populate {
                param($workspaceRoot)
                Copy-ShellPayload -SourceRoot $winUnpackedRootPath -DestinationRoot $workspaceRoot
            })) | Out-Null
    $packageEntries.Add((New-PackageArchive -PackageId "app-core" -Version $releaseIdResolved -Populate {
                param($workspaceRoot)
                foreach ($directoryName in @("backend", "frontend-dist", "config", "GPT_SoVITS", "tools")) {
                    $sourcePath = Join-Path $appCoreRoot $directoryName
                    Copy-DirectoryContents -SourcePath $sourcePath -DestinationPath (Join-Path $workspaceRoot $directoryName)
                }
                Copy-RuntimeSourcePackage -SourcePath (Join-Path $projectRoot "runtime") -DestinationPath (Join-Path $workspaceRoot "runtime")
            })) | Out-Null

    if ($includeRuntimePackage) {
        $packageEntries.Add((New-PackageArchive -PackageId "runtime" -Version $runtimeVersion -Populate {
                    param($workspaceRoot)
                    Copy-DirectoryContents -SourcePath $runtimeRoot -DestinationPath (Join-Path $workspaceRoot "runtime")
                })) | Out-Null
    }
    if ($includeModelsPackage) {
        $packageEntries.Add((New-PackageArchive -PackageId "models" -Version $modelsVersion -Populate {
                    param($workspaceRoot)
                    Copy-DirectoryContents -SourcePath $modelsRoot -DestinationPath (Join-Path $workspaceRoot "models")
                })) | Out-Null
    }
    if ($includePretrainedModelsPackage) {
        $packageEntries.Add((New-PackageArchive -PackageId "pretrained-models" -Version $pretrainedModelsVersion -Populate {
                    param($workspaceRoot)
                    Copy-DirectoryContents -SourcePath $pretrainedModelsRoot -DestinationPath (Join-Path $workspaceRoot "pretrained_models")
                })) | Out-Null
    }

    $packagesJson = $packageEntries | ConvertTo-Json -Depth 20
    $packagesPayloadPath = Join-Path $temporaryRoot "packages.json"
    Write-Utf8File -Path $packagesPayloadPath -Content $packagesJson
    Invoke-NativeStep -Label "Write layered release manifest" `
        -WorkingDirectory $desktopRoot `
        -FilePath "powershell.exe" `
        -Arguments @(
            "-NoProfile",
            "-ExecutionPolicy", "Bypass",
            "-File", $writeUpdateManifestScript,
            "-ManifestPath", $manifestPath,
            "-ReleaseId", $releaseIdResolved,
            "-Channel", $Channel,
            "-ReleaseKind", $releaseKind,
            "-UpdateKind", "application",
            "-NotesUrl", $NotesUrl,
            "-PackagesPath", $packagesPayloadPath
        )
}
finally {
    Remove-PathIfExists -Path $temporaryRoot -AllowedRoot $releaseRootPath
}

Write-Host "[build-layered-release] Layered release artifacts completed:"
foreach ($packageEntry in $packageEntries) {
    Write-Host ("  - {0}: {1}" -f [string]$packageEntry.packageId, [string]$packageEntry.filePath)
}
Write-Host "  - manifest: $manifestPath"
Write-Host "  - next: npm run package:update:online -- -LayeredReleaseRoot $releaseRootPath -ReleaseId $releaseIdResolved"
