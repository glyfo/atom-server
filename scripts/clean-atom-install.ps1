# Safely removes a current-user Atom Server installation.
#
# Default mode is a read-only preview. Use -Remove to make changes. The current
# HyperFrames cache is inside Atom's workspace and is removed with it. Add
# -IncludeLegacyHyperFramesCache only to erase the old pre-0.6.18 external cache.
[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'High')]
param(
    [switch]$Remove,
    [switch]$IncludeLegacyHyperFramesCache
)

$ErrorActionPreference = 'Stop'

if (-not $IsWindows -and $env:OS -ne 'Windows_NT') {
    throw 'This cleanup script supports Windows only.'
}

$atomRoot = Join-Path $env:LOCALAPPDATA 'Atom'
$legacyRoot = Join-Path $env:LOCALAPPDATA 'GlyfoLabs\Atom'
$legacyHyperframesCache = Join-Path $env:USERPROFILE '.cache\hyperframes'
$gpuPreferences = 'HKCU:\Software\Microsoft\DirectX\UserGpuPreferences'

function Test-AtomServerWorkspace {
    param([Parameter(Mandatory = $true)][string]$Path)

    if (-not (Test-Path -LiteralPath $Path -PathType Container)) { return $false }

    $launcher = Join-Path $Path 'atom.cmd'
    if (Test-Path -LiteralPath $launcher -PathType Leaf) {
        $launcherText = Get-Content -LiteralPath $launcher -Raw
        if ($launcherText -match '-m atom_server') { return $true }
    }

    $package = Join-Path $Path 'atom_server\__init__.py'
    if (Test-Path -LiteralPath $package -PathType Leaf) {
        return (Get-Content -LiteralPath $package -Raw) -match 'Atom Server'
    }

    throw "Refusing to remove '$Path': it is not recognizably an Atom Server workspace."
}

function Stop-AtomServerWorkspace {
    param([Parameter(Mandatory = $true)][string]$Path)

    $launcher = Join-Path $Path 'atom.cmd'
    if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) { return }

    & $launcher stop | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Atom Server in '$Path' did not stop safely. No files were removed."
    }
}

$workspaceTargets = @()
foreach ($workspace in @($atomRoot, $legacyRoot)) {
    if (Test-AtomServerWorkspace $workspace) { $workspaceTargets += $workspace }
}
$legacyCacheTarget = if ($IncludeLegacyHyperFramesCache -and (Test-Path -LiteralPath $legacyHyperframesCache -PathType Container)) { $legacyHyperframesCache } else { $null }

Write-Host 'Atom Server cleanup plan:'
if ($workspaceTargets.Count -gt 0) {
    $workspaceTargets | ForEach-Object { Write-Host "  workspace: $_" }
} else {
    Write-Host '  workspace: none found'
}
if ($legacyCacheTarget) {
    Write-Host "  legacy HyperFrames cache: $legacyCacheTarget"
} elseif (Test-Path -LiteralPath $legacyHyperframesCache -PathType Container) {
    Write-Host "  legacy HyperFrames cache retained (pass -IncludeLegacyHyperFramesCache to remove it): $legacyHyperframesCache"
}

if (-not $Remove) {
    Write-Host 'Preview only: no files, PATH entries, or GPU preferences were changed.'
    Write-Host 'To remove the verified Atom workspaces, re-run with: -Remove'
    Write-Host 'To also remove the legacy external HyperFrames cache, add: -IncludeLegacyHyperFramesCache'
    return
}

foreach ($workspace in $workspaceTargets) {
    Stop-AtomServerWorkspace $workspace
}

$preferencePrefixes = @($workspaceTargets | ForEach-Object { "$_\" })
if ($legacyCacheTarget) { $preferencePrefixes += "$legacyCacheTarget\" }
if (Test-Path -LiteralPath $gpuPreferences) {
    $properties = @(
        (Get-ItemProperty -LiteralPath $gpuPreferences).PSObject.Properties |
            Where-Object {
                $name = $_.Name
                $preferencePrefixes | Where-Object {
                    $name.StartsWith($_, [System.StringComparison]::OrdinalIgnoreCase)
                }
            }
    )
    foreach ($property in $properties) {
        if ($PSCmdlet.ShouldProcess("GPU preference '$($property.Name)'", 'Remove')) {
            Remove-ItemProperty -LiteralPath $gpuPreferences -Name $property.Name -Force
        }
    }
}

$removalTargets = @($workspaceTargets)
if ($legacyCacheTarget) { $removalTargets += $legacyCacheTarget }
foreach ($target in $removalTargets) {
    if ($PSCmdlet.ShouldProcess($target, 'Remove Atom Server files')) {
        Remove-Item -LiteralPath $target -Recurse -Force
    }
}

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if ($null -ne $userPath) {
    $newPath = @($userPath -split ';' | Where-Object {
        $_ -and
        -not $_.Equals($atomRoot, [System.StringComparison]::OrdinalIgnoreCase) -and
        -not $_.Equals($legacyRoot, [System.StringComparison]::OrdinalIgnoreCase)
    }) -join ';'
    if ($newPath -ne $userPath -and $PSCmdlet.ShouldProcess('User PATH', 'Remove Atom Server entries')) {
        [Environment]::SetEnvironmentVariable('Path', $newPath, 'User')
    }
}

Write-Host 'Atom Server cleanup completed. Restart Windows before installing a fresh node.'
