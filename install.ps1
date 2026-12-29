# Atom installer. Runs in the current user's profile without elevation.
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 GLYFO LABS LLC
[CmdletBinding()]
param(
    [string]$Version = "latest",
    [string]$Repository = "https://github.com/glyfo/atom-server/releases/download",
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
if ($Version -eq "latest") {
    $latestRelease = Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/glyfo/atom-server/releases/latest"
    $latestReleaseUri = $latestRelease.BaseResponse.ResponseUri
    if (-not $latestReleaseUri) { $latestReleaseUri = $latestRelease.BaseResponse.RequestMessage.RequestUri }
    $latestTag = [regex]::Match([string]$latestReleaseUri, '/releases/tag/(?<version>v[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?)$')
    if (-not $latestTag.Success) { throw "Could not resolve the latest Atom Server release from GitHub's release redirect." }
    $Version = $latestTag.Groups["version"].Value
}
$displayVersion = $Version -replace '^v', ''
Write-Host "Installing Atom Server $displayVersion"
if (-not $IsWindows -and $env:OS -ne "Windows_NT") {
    throw "Atom supports Windows. Run this installer in Windows PowerShell or PowerShell on Windows."
}
if ($PSVersionTable.PSVersion.Major -lt 5) {
    throw "Atom requires PowerShell 5.1 or later."
}

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { $python = Get-Command py -ErrorAction SilentlyContinue }
if (-not $python) {
    throw "Python 3.10 or later is required. Install it for your user from https://www.python.org/downloads/windows/ and run this command again."
}
$versionOutput = if ($python.Name -eq "py") { & py -3 --version 2>&1 } else { & python --version 2>&1 }
if ($versionOutput -notmatch 'Python 3\.(1[0-9]|[2-9][0-9])') {
    throw "Atom requires Python 3.10 or later. Found: $versionOutput"
}

$workspace = Join-Path $env:LOCALAPPDATA "Atom"
$legacyWorkspace = Join-Path $env:LOCALAPPDATA "GlyfoLabs\Atom"

function Clear-StaleAtomServerRecord {
    param([string]$TargetWorkspace)

    $statePath = Join-Path $TargetWorkspace "state.json"
    $hyperframesPath = Join-Path $TargetWorkspace "hyperframes-processes.json"
    $staleState = $false
    $liveServer = $false
    $state = $null
    try {
        if (Test-Path $statePath) {
            $state = Get-Content -Raw -Path $statePath | ConvertFrom-Json
            if ($state.server) {
                $processId = 0
                if (-not [int]::TryParse([string]$state.server.pid, [ref]$processId) -or $processId -le 0) { return $false }
                $process = Get-Process -Id $processId -ErrorAction SilentlyContinue
                $identity = if ($process) { Get-CimInstance Win32_Process -Filter "ProcessId = $processId" -ErrorAction SilentlyContinue } else { $null }
                $marker = [string]$state.server.marker
                if (-not $process -or ($marker -and $identity.CommandLine -and $identity.CommandLine.IndexOf($marker, [StringComparison]::OrdinalIgnoreCase) -lt 0)) {
                    $state.server = $null
                    $staleState = $true
                } else {
                    $liveServer = $true
                }
            }
        }
    } catch {
        return $false
    }

    $processRecords = $null
    $staleProcesses = $false
    if (Test-Path $hyperframesPath) {
        try {
            $processRecords = Get-Content -Raw -Path $hyperframesPath | ConvertFrom-Json
            foreach ($provider in @($processRecords.PSObject.Properties.Name)) {
                $record = $processRecords.$provider
                $processId = 0
                if (-not [int]::TryParse([string]$record.pid, [ref]$processId) -or $processId -le 0) { return $false }
                $process = Get-Process -Id $processId -ErrorAction SilentlyContinue
                $identity = if ($process) { Get-CimInstance Win32_Process -Filter "ProcessId = $processId" -ErrorAction SilentlyContinue } else { $null }
                $marker = [string]$record.marker
                if (-not $process -or ($marker -and $identity.CommandLine -and $identity.CommandLine.IndexOf($marker, [StringComparison]::OrdinalIgnoreCase) -lt 0)) {
                    $processRecords.PSObject.Properties.Remove($provider)
                    $staleProcesses = $true
                }
            }
        } catch {
            return $false
        }
    }

    if ($staleState) {
        $stateTemp = "$statePath.tmp"
        $json = $state | ConvertTo-Json -Depth 10
        [IO.File]::WriteAllText($stateTemp, $json, [System.Text.UTF8Encoding]::new($false))
        Move-Item -Path $stateTemp -Destination $statePath -Force
    }
    if ($staleProcesses) {
        $recordsTemp = "$hyperframesPath.tmp"
        $json = $processRecords | ConvertTo-Json -Depth 10
        [IO.File]::WriteAllText($recordsTemp, $json, [System.Text.UTF8Encoding]::new($false))
        Move-Item -Path $recordsTemp -Destination $hyperframesPath -Force
    }

    # Retry the old stop command after clearing only records proven stale.
    # A live server with no stale records still needs manual intervention.
    return (-not $liveServer) -or $staleState -or $staleProcesses
}

function Stop-AtomServices {
    param([string]$Launcher, [string]$TargetWorkspace)

    $null = & $Launcher stop 2>&1
    if ($LASTEXITCODE -eq 0) { return $true }

    # Older Atom versions can mistake stale Windows PIDs for live processes.
    # Clear only records confirmed dead or associated with a different command line.
    if (-not (Clear-StaleAtomServerRecord $TargetWorkspace)) { return $false }
    $null = & $Launcher stop 2>&1
    return $LASTEXITCODE -eq 0
}

if (-not (Test-Path $workspace) -and (Test-Path $legacyWorkspace)) {
    $legacyLauncher = Join-Path $legacyWorkspace "atom.cmd"
    if (Test-Path $legacyLauncher) {
        if (-not (Stop-AtomServices $legacyLauncher $legacyWorkspace)) {
            Write-Error "Atom could not safely stop its legacy services. No files were moved. Run atom stop, then run the installer again."
            exit 1
        }
    }
    Move-Item -Path $legacyWorkspace -Destination $workspace
}
New-Item -ItemType Directory -Force -Path $workspace, (Join-Path $workspace "runtimes"), (Join-Path $workspace "models"), (Join-Path $workspace "logs") | Out-Null
$existingLauncher = Join-Path $workspace "atom.cmd"
if (Test-Path $existingLauncher) {
    if (-not (Stop-AtomServices $existingLauncher $workspace)) {
        Write-Error "Atom could not safely stop its existing services. No files were updated. Run atom stop, then run the installer again."
        exit 1
    }
}
$drive = Get-PSDrive -Name ([IO.Path]::GetPathRoot($workspace).TrimEnd(':','\'))
if ($drive.Free -lt 2GB) {
    Write-Warning "Less than 2 GB is free on the Atom drive. The management API can run, but the registered model cannot be deployed until you free storage."
}

# Install the server-owned WebGL motion runtime in an isolated, pinned Python environment.
# Chromium uses ANGLE/D3D11 at render time; Atom reports a GPU skill ready only when it
# identifies a hardware renderer rather than SwiftShader/software rendering.
$graphicsVersion = "1.56.0"
$graphicsRuntime = Join-Path $workspace "runtimes\graphics-playwright-$graphicsVersion"
$graphicsPython = Join-Path $graphicsRuntime "Scripts\python.exe"
$graphicsBrowsers = Join-Path $workspace "browsers\playwright"
if (-not (Test-Path $graphicsPython)) {
    $stagingRuntime = Join-Path $workspace "runtimes\graphics-playwright-$graphicsVersion.installing"
    if (Test-Path $stagingRuntime) { Remove-Item -Recurse -Force $stagingRuntime }
    if ($python.Name -eq "py") { & py -3 -m venv $stagingRuntime } else { & $python.Source -m venv $stagingRuntime }
    if ($LASTEXITCODE -ne 0) { throw "Could not create the isolated Atom graphics runtime." }
    $stagingPython = Join-Path $stagingRuntime "Scripts\python.exe"
    & $stagingPython -m pip install --disable-pip-version-check "playwright==$graphicsVersion"
    if ($LASTEXITCODE -ne 0) { Remove-Item -Recurse -Force $stagingRuntime -ErrorAction SilentlyContinue; throw "Could not install Playwright for the Atom GPU graphics runtime." }
    Move-Item -Path $stagingRuntime -Destination $graphicsRuntime
}

# Install the pinned HyperFrames Producer runtime and LGPL FFmpeg build in Atom's workspace.
$nodeVersion = "22.20.0"
$nodeRoot = Join-Path $workspace "runtimes\node-v$nodeVersion-win-x64"
$nodeExe = Join-Path $nodeRoot "node-v$nodeVersion-win-x64\node.exe"
$nodeZip = Join-Path $workspace "runtimes\node-v$nodeVersion-win-x64.zip"
if (-not (Test-Path $nodeExe)) {
    Invoke-WebRequest -UseBasicParsing -Uri "https://nodejs.org/dist/v$nodeVersion/node-v$nodeVersion-win-x64.zip" -OutFile $nodeZip
    $nodeHash = (Get-FileHash -Algorithm SHA256 $nodeZip).Hash.ToLowerInvariant()
    if ($nodeHash -ne "bb819d6eb8f5bfda294bbc83a7e4ec6539da67c4233d54b0d655b9248b15e29d") { Remove-Item -Force $nodeZip; throw "Node.js archive checksum did not match." }
    Expand-Archive -Path $nodeZip -DestinationPath $nodeRoot -Force
    Remove-Item -Force $nodeZip
}

$ffmpegRoot = Join-Path $workspace "runtimes\ffmpeg-N-130772-g8f210b5753-lgpl"
$ffmpegExe = Join-Path $ffmpegRoot "ffmpeg-N-130772-g8f210b5753-win64-lgpl\bin\ffmpeg.exe"
$ffmpegZip = Join-Path $workspace "runtimes\ffmpeg-N-130772-g8f210b5753-win64-lgpl.zip"
if (-not (Test-Path $ffmpegExe)) {
    Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-12-25-12-42/ffmpeg-N-130772-g8f210b5753-win64-lgpl.zip" -OutFile $ffmpegZip
    $ffmpegHash = (Get-FileHash -Algorithm SHA256 $ffmpegZip).Hash.ToLowerInvariant()
    if ($ffmpegHash -ne "b4dccdfcd207271858b0362191e8c17f19e3490c07c3d7668dc041f11f8f4de8") { Remove-Item -Force $ffmpegZip; throw "FFmpeg archive checksum did not match." }
    Expand-Archive -Path $ffmpegZip -DestinationPath $ffmpegRoot -Force
    Remove-Item -Force $ffmpegZip
}

$hyperframesRoot = Join-Path $workspace "hyperframes"
$hyperframesCache = Join-Path $workspace "browsers\hyperframes"
$env:HYPERFRAMES_CACHE_DIR = $hyperframesCache
New-Item -ItemType Directory -Force -Path $hyperframesRoot | Out-Null
# One release asset holds every file of the server. It is checked against the SHA-256 that the release publishes.
$releaseZip = Join-Path $env:TEMP "atom-server-$Version.zip"
$releaseRoot = Join-Path $env:TEMP "atom-server-$Version"
Invoke-WebRequest -UseBasicParsing -Uri "$Repository/$Version/atom-server-$Version.zip" -OutFile $releaseZip
# GitHub serves the .sha256 asset as application/octet-stream, and Invoke-WebRequest then gives its Content as bytes, not text: save it and read the file.
$releaseSumsFile = "$releaseZip.sha256"
Invoke-WebRequest -UseBasicParsing -Uri "$Repository/$Version/atom-server-$Version.zip.sha256" -OutFile $releaseSumsFile
$expectedHash = ((Get-Content -Raw -Path $releaseSumsFile).Trim() -split '\s+')[0].ToLowerInvariant()
Remove-Item -Force $releaseSumsFile
$actualHash = (Get-FileHash -Algorithm SHA256 $releaseZip).Hash.ToLowerInvariant()
if ($actualHash -ne $expectedHash) { Remove-Item -Force $releaseZip; throw "The Atom Server release does not match its SHA-256 (expected $expectedHash, downloaded $actualHash)." }
if (Test-Path $releaseRoot) { Remove-Item -Recurse -Force $releaseRoot }
Expand-Archive -Path $releaseZip -DestinationPath $releaseRoot -Force
Remove-Item -Force $releaseZip
foreach ($file in @("package.json", "package-lock.json", "server.mjs", "patch-engine-gpu.mjs")) {
    $destination = Join-Path $hyperframesRoot $file
    $temporary = "$destination.download"
    Copy-Item -Force (Join-Path $releaseRoot "hyperframes\$file") $temporary
    Move-Item -Force $temporary $destination
}
$premiumEffectsSource = Join-Path $releaseRoot "hyperframes\premium-effects"
if (-not (Test-Path $premiumEffectsSource)) { throw "The Atom Server release is missing the premium HyperFrames effects library." }
$premiumEffectsDestination = Join-Path $hyperframesRoot "premium-effects"
if (Test-Path $premiumEffectsDestination) { Remove-Item -Recurse -Force $premiumEffectsDestination }
Copy-Item -Recurse -Force $premiumEffectsSource $premiumEffectsDestination
$env:PATH = "$(Split-Path $nodeExe);$(Split-Path $ffmpegExe);$env:PATH"
$npmLog = Join-Path $workspace "logs\hyperframes-install.log"
$installedLock = Join-Path $hyperframesRoot ".atom-installed-lock.sha256"
$desiredLockHash = (Get-FileHash -Algorithm SHA256 (Join-Path $hyperframesRoot "package-lock.json")).Hash.ToLowerInvariant()
$producerModule = Join-Path $hyperframesRoot "node_modules\@hyperframes\producer\package.json"
$installedLockHash = if (Test-Path $installedLock) { (Get-Content -Raw $installedLock).Trim() } else { "" }
if (-not (Test-Path $producerModule) -or $installedLockHash -ne $desiredLockHash) {
    & (Join-Path (Split-Path $nodeExe) "npm.cmd") ci --prefix $hyperframesRoot --no-audit --no-fund *> $npmLog
    if ($LASTEXITCODE -ne 0) { throw "HyperFrames dependencies failed to install. See logs/hyperframes-install.log." }
    Set-Content -Path $installedLock -Value $desiredLockHash -Encoding Ascii
}
& $nodeExe (Join-Path $hyperframesRoot "patch-engine-gpu.mjs")
if ($LASTEXITCODE -ne 0) { throw "Could not apply the pinned HyperFrames NVIDIA launch patch. See logs/hyperframes-install.log." }
$hyperframesPackage = Get-Content -Raw -Path (Join-Path $hyperframesRoot "package.json") | ConvertFrom-Json
$expectedHyperframesVersion = [string]$hyperframesPackage.dependencies.'@hyperframes/producer'
$previousHyperframesVersion = $env:ATOM_HYPERFRAMES_VERSION
try {
    $env:ATOM_HYPERFRAMES_VERSION = $expectedHyperframesVersion
    & $nodeExe (Join-Path $hyperframesRoot "server.mjs") --check *>> $npmLog
    if ($LASTEXITCODE -ne 0) { throw "HyperFrames runtime version check failed. See logs/hyperframes-install.log." }
} finally {
    $env:ATOM_HYPERFRAMES_VERSION = $previousHyperframesVersion
}

# Keep the upstream runtime byte-for-byte as pinned by package-lock.json. The
# previous installer edited HyperFrames' private browser-manager source to add a
# GPU flag; every upstream layout change could then turn an otherwise safe
# runtime update into an install failure. Windows' per-executable GPU preference
# below selects the RTX, and Atom verifies the renderer with a WebGL probe.
& (Join-Path (Split-Path $nodeExe) "npx.cmd") --prefix $hyperframesRoot --no-install hyperframes browser ensure *>> $npmLog
if ($LASTEXITCODE -ne 0) { throw "HyperFrames Chromium setup failed. See logs/hyperframes-install.log." }
$hyperframesBrowserPathOutput = & (Join-Path (Split-Path $nodeExe) "npx.cmd") --prefix $hyperframesRoot --no-install hyperframes browser path 2>> $npmLog | Select-Object -Last 1
$hyperframesHeadlessShell = if ($null -eq $hyperframesBrowserPathOutput) { "" } else { ([string]$hyperframesBrowserPathOutput).Trim() }
if (-not $hyperframesHeadlessShell -or -not (Test-Path $hyperframesHeadlessShell)) { throw "HyperFrames did not report an executable Chromium path after browser setup." }

# Ask Windows to route Atom's two isolated browser runtimes to its high-performance
# adapter (the RTX on hybrid-GPU systems). Both live under Atom\browsers, but GPU
# selection is per executable, so HyperFrames and Playwright remain separate.
function Set-AtomHighPerformanceGpuPreference {
    param([string[]]$BrowserRoots)

    $preferenceKey = "HKCU:\Software\Microsoft\DirectX\UserGpuPreferences"
    New-Item -Path $preferenceKey -Force | Out-Null
    $browserNames = @("chrome-headless-shell.exe", "headless_shell.exe", "chrome.exe")
    $configured = @()
    foreach ($root in $BrowserRoots) {
        if (-not (Test-Path $root)) { continue }
        $executables = Get-ChildItem -Path $root -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $browserNames -contains $_.Name }
        foreach ($executable in $executables) {
            New-ItemProperty -Path $preferenceKey -Name $executable.FullName -Value "GpuPreference=2;" -PropertyType String -Force | Out-Null
            $configured += $executable.FullName
        }
    }
    if ($configured.Count -eq 0) { throw "Could not find Atom-managed Chromium executables to configure for the high-performance GPU." }
    return $configured
}

# Configure and verify only the exact executable HyperFrames resolved. Do not scan a
# cache: a stale browser must never become the GPU target after an update.
$preferenceKey = "HKCU:\Software\Microsoft\DirectX\UserGpuPreferences"
New-ItemProperty -Path $preferenceKey -Name $hyperframesHeadlessShell -Value "GpuPreference=2;" -PropertyType String -Force | Out-Null
$configuredPreference = Get-ItemPropertyValue -Path $preferenceKey -Name $hyperframesHeadlessShell -ErrorAction Stop
if ($configuredPreference -notmatch 'GpuPreference=2') { throw "Windows did not persist the RTX preference for the HyperFrames Chromium executable." }

# Also repairs a partial install where the isolated Python runtime exists but Chromium
# was removed. Playwright resolves the exact Chromium revision pinned by its package.
New-Item -ItemType Directory -Force -Path $graphicsBrowsers | Out-Null
$previousBrowserPath = $env:PLAYWRIGHT_BROWSERS_PATH
try {
    $env:PLAYWRIGHT_BROWSERS_PATH = $graphicsBrowsers
    & $graphicsPython -m playwright install chromium
    if ($LASTEXITCODE -ne 0) { throw "Could not install the pinned Chromium browser for Atom GPU graphics." }
} finally {
    $env:PLAYWRIGHT_BROWSERS_PATH = $previousBrowserPath
}
Set-AtomHighPerformanceGpuPreference -BrowserRoots @($graphicsBrowsers)

# The server is one Python package. Replace the whole folder, so that no file of an older version stays, and remove the loose files that
# versions before 0.6 installed.
$packageTarget = Join-Path $workspace "atom_server"
if (Test-Path $packageTarget) { Remove-Item -Recurse -Force $packageTarget }
Copy-Item -Recurse -Force (Join-Path $releaseRoot "atom_server") $packageTarget
foreach ($legacy in @("atom.py", "media_motion.py", "server_graphics.py", "server_hyperframes.py", "server_gpu.py", "server_jobs.py")) {
    Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $workspace $legacy)
}
$config = Join-Path $workspace "atom.json"
$registryConfig = "$config.download"
Copy-Item -Force (Join-Path $packageTarget "atom.json") $registryConfig
if (-not (Test-Path $config)) {
    Move-Item -Force $registryConfig $config
} else {
    $configValue = Get-Content -Raw -Path $config | ConvertFrom-Json
    $registryValue = Get-Content -Raw -Path $registryConfig | ConvertFrom-Json
    foreach ($property in @("id", "host", "port")) {
        if ($configValue.PSObject.Properties.Name -contains $property) {
            $registryValue.$property = $configValue.$property
        }
    }
    if ($registryValue.port -eq 8090) { $registryValue.port = 9077 }
    if ($registryValue.host -eq "127.0.0.1") { $registryValue.host = "0.0.0.0" }
    $registryValue | ConvertTo-Json -Depth 10 | Set-Content -Path $config -Encoding utf8
    Remove-Item -Force $registryConfig
}

# Keep node identity and network settings. Atom refreshes its managed model registry.
$launcher = Join-Path $workspace "atom.cmd"
$pythonCommand = if ($python.Name -eq "py") { "py -3" } else { '"' + $python.Source + '"' }
$launcherContent = "@echo off`r`nset `"PLAYWRIGHT_BROWSERS_PATH=$graphicsBrowsers`"`r`nset `"HYPERFRAMES_CACHE_DIR=$hyperframesCache`"`r`nset `"PRODUCER_HEADLESS_SHELL_PATH=$hyperframesHeadlessShell`"`r`nset `"PYTHONPATH=$workspace;$graphicsRuntime\Lib\site-packages;%PYTHONPATH%`"`r`nset `"PATH=$(Split-Path $nodeExe);$(Split-Path $ffmpegExe);%PATH%`"`r`nset `"ATOM_HYPERFRAMES_NODE=$nodeExe`"`r`n$pythonCommand -m atom_server %*`r`n"
Set-Content -Path $launcher -Value $launcherContent -Encoding Ascii

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
$pathParts = @($userPath -split ';' | Where-Object { $_ -and $_ -ne $legacyWorkspace })
if ($pathParts -notcontains $workspace) {
    $newPath = (@($pathParts) + $workspace) -join ';'
    [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
}
if (($env:Path -split ';') -notcontains $workspace) { $env:Path = "$workspace;$env:Path" }

Remove-Item -Recurse -Force $releaseRoot
if ($NoStart) {
    Write-Host "Atom server $($Version -replace '^v', '') is staged without starting. Run: atom start"
} else {
    Write-Host "Starting Atom Server $displayVersion; preparing all configured runtimes and models..."
    # The code of `start` is replaced by the one `pair` makes at the end, so only that last one is shown.
    & $launcher start | Where-Object { $_ -notmatch '^(Pairing code:|Create a code:)' }
    if ($LASTEXITCODE -ne 0) { throw "Atom Server did not start after installation." }
    $bootstrapReady = $false
    for ($attempt = 1; $attempt -le 2160; $attempt++) {
        if (Test-Path -LiteralPath (Join-Path $workspace "state.json")) {
            $nodeState = Get-Content -Raw -LiteralPath (Join-Path $workspace "state.json") | ConvertFrom-Json
            $bootstrap = $nodeState.bootstrap
            if ($bootstrap.status -in @("ready", "complete", "completed")) { $bootstrapReady = $true; break }
            if ($bootstrap.status -eq "failed") { throw "Atom Server $displayVersion bootstrap failed: $($bootstrap.detail). See logs\bootstrap.log." }
        }
        if (($attempt % 12) -eq 0) { Write-Host "Atom Server $displayVersion is preparing configured runtimes and models ($([int]($attempt / 12)) min elapsed)..." }
        Start-Sleep -Seconds 5
    }
    if (-not $bootstrapReady) { throw "Atom Server $displayVersion is running, but full runtime/model preparation exceeded 180 minutes. See logs\bootstrap.log." }

    $probeRoot = Join-Path $env:TEMP ("atom-install-gpu-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $probeRoot -Force | Out-Null
    try {
        $probeHtml = Join-Path $probeRoot "probe.html"
        $probeOut = Join-Path $probeRoot "stdout.txt"
        $probeErr = Join-Path $probeRoot "stderr.txt"
        $probeProfile = Join-Path $probeRoot "profile"
        @'
<!doctype html><pre id="atom-install-gpu">pending</pre><script>
const gl = document.createElement('canvas').getContext('webgl2') || document.createElement('canvas').getContext('webgl');
const ext = gl && gl.getExtension('WEBGL_debug_renderer_info');
document.getElementById('atom-install-gpu').textContent = JSON.stringify({webgl:!!gl,renderer:ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : null});
</script>
'@ | Set-Content -LiteralPath $probeHtml -Encoding utf8
        $probeUri = ([uri]$probeHtml).AbsoluteUri
        $probeArgs = @("--headless=new", "--use-gl=angle", "--use-angle=d3d11", "--force_high_performance_gpu", "--enable-webgl", "--ignore-gpu-blocklist", "--disable-software-rasterizer", "--no-first-run", "--user-data-dir=$probeProfile", "--dump-dom", $probeUri)
        $probeProcess = Start-Process -FilePath $hyperframesHeadlessShell -ArgumentList $probeArgs -RedirectStandardOutput $probeOut -RedirectStandardError $probeErr -PassThru -NoNewWindow
        if (-not $probeProcess.WaitForExit(60000)) { Stop-Process -Id $probeProcess.Id -Force -ErrorAction SilentlyContinue; throw "HyperFrames Chromium GPU verification timed out." }
        $probeOutput = if (Test-Path -LiteralPath $probeOut) { Get-Content -Raw -LiteralPath $probeOut } else { "" }
        $probeMatch = [regex]::Match([string]$probeOutput, '<pre id="atom-install-gpu">(?<json>.*?)</pre>', [System.Text.RegularExpressions.RegexOptions]::Singleline)
        if (-not $probeMatch.Success) { throw "HyperFrames Chromium returned no WebGL result. See installer temporary stderr at $probeErr." }
        $probeResult = $probeMatch.Groups["json"].Value | ConvertFrom-Json
        if (-not $probeResult.webgl -or [string]$probeResult.renderer -notmatch "NVIDIA") { throw "HyperFrames Chromium did not verify NVIDIA WebGL. Renderer: $($probeResult.renderer)" }
    } finally {
        Remove-Item -LiteralPath $probeRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
    Write-Host "Atom Server $displayVersion is installed and started; configured runtimes/models are ready and HyperFrames WebGL is using $($probeResult.renderer)."
    $freshPairing = & $launcher pair
    Write-Host "Use this fresh code to connect after installation:`n$freshPairing"
}
