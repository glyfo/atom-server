# Diagnose the exact Chromium executable that Atom HyperFrames uses.
# This script only reads system state and launches a temporary local WebGL probe.
[CmdletBinding()]
param(
    [string]$AtomRoot = (Join-Path $env:LOCALAPPDATA 'Atom'),
    [int]$TimeoutSeconds = 45
)

$ErrorActionPreference = 'Stop'

if (-not $IsWindows -and $env:OS -ne 'Windows_NT') {
    throw 'This diagnostic supports Windows only.'
}

$logs = Join-Path $AtomRoot 'logs'
if (-not (Test-Path -LiteralPath $logs -PathType Container)) {
    throw "Atom logs directory was not found: $logs"
}

# `irm | iex` otherwise reduces many failures to the unhelpful command name
# `Invoke-Expression`. Preserve the actual location and stack in a local log.
trap {
    $failure = [ordered]@{
        generated_at = (Get-Date).ToUniversalTime().ToString('o')
        message = $_.Exception.Message
        line = $_.InvocationInfo.ScriptLineNumber
        command = $_.InvocationInfo.Line
        stack = $_.ScriptStackTrace
    }
    $failurePath = Join-Path $logs 'hyperframes-gpu-diagnostic-error.json'
    $failure | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $failurePath -Encoding utf8
    Write-Error ("HyperFrames GPU diagnostic failed at line {0}: {1}. Details: {2}" -f $failure.line, $failure.message, $failurePath)
    break
}

function Resolve-HyperFramesBrowser {
    param([string]$Root)

    $node = Get-ChildItem -LiteralPath (Join-Path $Root 'runtimes') -Filter node.exe -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -match 'node-v22\.20\.0-win-x64' } |
        Select-Object -First 1
    $npx = if ($node) { Join-Path $node.Directory.FullName 'npx.cmd' } else { $null }
    $hyperframes = Join-Path $Root 'hyperframes'
    if ($npx -and (Test-Path -LiteralPath $npx) -and (Test-Path -LiteralPath $hyperframes)) {
        $reportedRaw = & $npx --prefix $hyperframes --no-install hyperframes browser path 2>$null | Select-Object -Last 1
        $reported = if ($null -eq $reportedRaw) { '' } else { ([string]$reportedRaw).Trim() }
        if ($reported -and (Test-Path -LiteralPath $reported -PathType Leaf)) { return (Resolve-Path -LiteralPath $reported).Path }
    }
    $fallback = Get-ChildItem -LiteralPath (Join-Path $Root 'browsers\hyperframes') -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @('chrome-headless-shell.exe', 'headless_shell.exe') } |
        Sort-Object LastWriteTimeUtc -Descending |
        Select-Object -First 1
    if (-not $fallback) { throw 'HyperFrames Chromium executable was not found.' }
    return $fallback.FullName
}

function Read-GpuPreference {
    param([string]$Executable)

    $key = 'HKCU:\Software\Microsoft\DirectX\UserGpuPreferences'
    try { return Get-ItemPropertyValue -Path $key -Name $Executable -ErrorAction Stop } catch { return $null }
}

function Resolve-PlaywrightBrowser {
    param([string]$Root)

    $browser = Get-ChildItem -LiteralPath (Join-Path $Root 'browsers\playwright') -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @('chrome.exe', 'chrome-headless-shell.exe', 'headless_shell.exe') } |
        Sort-Object LastWriteTimeUtc -Descending |
        Select-Object -First 1
    if ($browser) { return $browser.FullName }
    return $null
}

function Invoke-WebGlProbe {
    param([string]$Executable, [string]$Name)

    $probeRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("atom-gpu-$Name-" + [guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Path $probeRoot -Force
    $probeHtml = Join-Path $probeRoot 'probe.html'
    $stdout = Join-Path $probeRoot 'stdout.txt'
    $stderr = Join-Path $probeRoot 'stderr.txt'
    $profile = Join-Path $probeRoot 'profile'
    $html = @'
<!doctype html><meta charset="utf-8"><pre id="atom-gpu-probe">pending</pre><script>
const canvas = document.createElement('canvas');
const gl = canvas.getContext('webgl2') || canvas.getContext('webgl');
const ext = gl && gl.getExtension('WEBGL_debug_renderer_info');
const result = { webgl: !!gl, vendor: ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : null, renderer: ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : null };
document.getElementById('atom-gpu-probe').textContent = JSON.stringify(result);
</script>
'@
    Set-Content -LiteralPath $probeHtml -Value $html -Encoding utf8
    $uri = ([uri]$probeHtml).AbsoluteUri
    $arguments = @('--headless=new', '--use-gl=angle', '--use-angle=d3d11', '--force_high_performance_gpu', '--enable-webgl', '--ignore-gpu-blocklist', '--disable-software-rasterizer', '--run-all-compositor-stages-before-draw', '--virtual-time-budget=3000', '--no-first-run', "--user-data-dir=$profile", '--dump-dom', $uri)
    $process = Start-Process -FilePath $Executable -ArgumentList $arguments -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru -NoNewWindow
    if ($null -eq $process) { throw "Chromium did not start: $Executable" }
    $completed = $process.WaitForExit($TimeoutSeconds * 1000)
    if (-not $completed) { Stop-Process -Id $process.Id -Force; $process.WaitForExit() }
    # Use statement form for compatibility with both Windows PowerShell 5.1 and PowerShell 7.
    $output = ''
    if (Test-Path -LiteralPath $stdout) { $output = [string](Get-Content -LiteralPath $stdout -Raw) }
    $errorOutput = ''
    if (Test-Path -LiteralPath $stderr) { $errorOutput = [string](Get-Content -LiteralPath $stderr -Raw) }
    $match = [regex]::Match($output, '<pre id="atom-gpu-probe">(?<json>.*?)</pre>', [System.Text.RegularExpressions.RegexOptions]::Singleline)
    $webgl = $null
    if ($match.Success) { try { $webgl = $match.Groups['json'].Value | ConvertFrom-Json } catch {} }
    $result = [ordered]@{ path = $Executable; gpu_preference = (Read-GpuPreference $Executable); exit_code = if ($completed) { $process.ExitCode } else { $null }; timed_out = -not $completed; arguments = $arguments; webgl = $webgl; stdout_tail = $output.Substring([Math]::Max(0, $output.Length - 4000)); stderr_tail = $errorOutput.Substring([Math]::Max(0, $errorOutput.Length - 4000)) }
    Remove-Item -LiteralPath $probeRoot -Recurse -Force -ErrorAction SilentlyContinue
    return $result
}

function Find-NvidiaSmi {
    $command = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $candidate = Join-Path $env:SystemRoot 'System32\nvidia-smi.exe'
    if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    return $null
}

$hyperframes = Invoke-WebGlProbe (Resolve-HyperFramesBrowser $AtomRoot) 'hyperframes'
$playwrightPath = Resolve-PlaywrightBrowser $AtomRoot
$playwright = if ($playwrightPath) { Invoke-WebGlProbe $playwrightPath 'playwright' } else { $null }

$nvidiaSmi = Find-NvidiaSmi
$nvidia = if ($nvidiaSmi) { (& $nvidiaSmi '--query-gpu=name,driver_version,temperature.gpu,utilization.gpu,memory.used,memory.total' '--format=csv,noheader,nounits' 2>&1 | Out-String).Trim() } else { $null }
$hyperframesRenderer = if ($hyperframes.webgl) { [string]$hyperframes.webgl.renderer } else { $null }
$playwrightRenderer = if ($playwright -and $playwright.webgl) { [string]$playwright.webgl.renderer } else { $null }
$report = [ordered]@{
    schema = 'atom.hyperframes-gpu-diagnostic/v1'
    generated_at = (Get-Date).ToUniversalTime().ToString('o')
    hyperframes = $hyperframes
    playwright = $playwright
    comparison = [ordered]@{ same_renderer = if ($playwright) { $hyperframesRenderer -eq $playwrightRenderer } else { $null }; hyperframes_renderer = $hyperframesRenderer; playwright_renderer = $playwrightRenderer }
    nvidia_smi = $nvidia
    video_controllers = @(Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion, VideoProcessor, AdapterRAM)
}
$reportPath = Join-Path $logs 'hyperframes-gpu-diagnostic.json'
$logPath = Join-Path $logs 'hyperframes-gpu-diagnostic.log'
$report | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $reportPath -Encoding utf8
"[$($report.generated_at)] hyperframes=$($hyperframes.path) hyperframes_renderer=$hyperframesRenderer playwright_renderer=$playwrightRenderer" | Set-Content -LiteralPath $logPath -Encoding utf8
Write-Host "HyperFrames GPU diagnostic written to $reportPath"
$report | ConvertTo-Json -Depth 6
if ($hyperframes.timed_out -or -not $hyperframes.webgl -or -not $hyperframesRenderer -or $hyperframesRenderer -notmatch 'NVIDIA') {
    # This is a diagnostic finding, not a PowerShell execution error.  In particular,
    # do not terminate a console when the documented irm | iex invocation is used.
    Write-Warning 'HyperFrames did not report an NVIDIA WebGL renderer. Review the JSON report above before changing the installation.'
}
