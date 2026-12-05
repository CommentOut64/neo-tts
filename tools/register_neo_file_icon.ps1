[CmdletBinding()]
param(
    [string]$IconPath = (Join-Path (Split-Path -Parent $PSScriptRoot) "frontend\public\neo-file.ico"),
    [switch]$Unregister
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$progId = "NeoTTS.Project"
$extKeyPath = "HKCU:\Software\Classes\.neo"
$progIdKeyPath = "HKCU:\Software\Classes\$progId"
$defaultIconKeyPath = Join-Path $progIdKeyPath "DefaultIcon"

function Invoke-ShellIconRefresh {
    $signature = @'
using System;
using System.Runtime.InteropServices;
public static class NeoShellNotify {
    [DllImport("shell32.dll", CharSet = CharSet.Auto, SetLastError = true)]
    public static extern void SHChangeNotify(int wEventId, int uFlags, IntPtr dwItem1, IntPtr dwItem2);
}
'@
    if (-not ("NeoShellNotify" -as [type])) {
        Add-Type -TypeDefinition $signature | Out-Null
    }
    # SHCNE_ASSOCCHANGED (0x08000000), SHCNF_IDLIST (0x0000)
    [NeoShellNotify]::SHChangeNotify(0x08000000, 0x0000, [IntPtr]::Zero, [IntPtr]::Zero)
}

if ($Unregister) {
    foreach ($key in @($extKeyPath, $progIdKeyPath)) {
        if (Test-Path -LiteralPath $key) {
            Remove-Item -LiteralPath $key -Recurse -Force
        }
    }
    Invoke-ShellIconRefresh
    Write-Host "Unregistered HKCU .neo file association."
    exit 0
}

$resolvedIcon = (Resolve-Path -LiteralPath $IconPath).Path
if (-not (Test-Path -LiteralPath $resolvedIcon)) {
    throw "Icon file not found: $IconPath"
}

New-Item -Path $extKeyPath -Force | Out-Null
Set-ItemProperty -LiteralPath $extKeyPath -Name "(Default)" -Value $progId
Set-ItemProperty -LiteralPath $extKeyPath -Name "Content Type" -Value "application/x-neotts-project"
Set-ItemProperty -LiteralPath $extKeyPath -Name "PerceivedType" -Value "document"

New-Item -Path $progIdKeyPath -Force | Out-Null
Set-ItemProperty -LiteralPath $progIdKeyPath -Name "(Default)" -Value "NeoTTS 语音合成工程"

New-Item -Path $defaultIconKeyPath -Force | Out-Null
Set-ItemProperty -LiteralPath $defaultIconKeyPath -Name "(Default)" -Value "$resolvedIcon,0"

Invoke-ShellIconRefresh
Write-Host "Registered .neo Windows icon -> $resolvedIcon,0"
