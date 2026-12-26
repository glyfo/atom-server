# Compare Atom's HyperFrames Chromium with Playwright Chromium. This script is read-only.
[CmdletBinding()]
param(
    [string]$AtomRoot = (Join-Path $env:LOCALAPPDATA 'Atom'),
    [int]$TimeoutSeconds = 45
)

$ValidatorVersion = '3.0.1'
Write-Host "Atom HyperFrames GPU validator v$ValidatorVersion"
$ErrorActionPreference = 'Stop'

function Find-Browser {
    param([string]$Root, [string]$Label)

    if (-not (Test-Path -LiteralPath $Root -PathType Container)) {
        if ($Label -eq 'HyperFrames') { throw "HyperFrames browser folder was not found: $Root" }
        return $null
    }
    $browser = Get-ChildItem -LiteralPath $Root -Recurse -File -ErrorAction Stop |
        Where-Object { $_.Name -in @('chrome-headless-shell.exe', 'headless_shell.exe', 'chrome.exe') } |
        Sort-Object LastWriteTimeUtc -Descending |
        Select-Object -First 1
    if ($null -eq $browser) {
        if ($Label -eq 'HyperFrames') { throw "HyperFrames Chromium executable was not found under: $Root" }
        return $null
    }
    return [string]$browser.FullName
}

function Invoke-WebGlProbe {
    param([string]$Executable, [string]$Label, [int]$Timeout)

    if (-not $Executable -or -not (Test-Path -LiteralPath $Executable -PathType Leaf)) { throw "$Label executable was not found: $Executable" }
    $directory = Join-Path ([System.IO.Path]::GetTempPath()) ("atom-gpu-" + [guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Path $directory -Force
    try {
        $page = Join-Path $directory 'probe.html'
        $stdout = Join-Path $directory 'stdout.txt'
        $stderr = Join-Path $directory 'stderr.txt'
        $profile = Join-Path $directory 'profile'
        @'
<!doctype html><pre id="result">pending</pre><script>
const gl = document.createElement('canvas').getContext('webgl2') || document.createElement('canvas').getContext('webgl');
const extension = gl && gl.getExtension('WEBGL_debug_renderer_info');
document.getElementById('result').textContent = JSON.stringify({webgl: !!gl, vendor: extension ? gl.getParameter(extension.UNMASKED_VENDOR_WEBGL) : null, renderer: extension ? gl.getParameter(extension.UNMASKED_RENDERER_WEBGL) : null});
</script>
'@ | Set-Content -LiteralPath $page -Encoding utf8
        $arguments = @('--headless=new', '--use-gl=angle', '--use-angle=d3d11', '--force_high_performance_gpu', '--enable-webgl', '--ignore-gpu-blocklist', '--disable-software-rasterizer', '--no-first-run', "--user-data-dir=$profile", '--dump-dom', ([uri]$page).AbsoluteUri)
        $process = Start-Process -FilePath $Executable -ArgumentList $arguments -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru -NoNewWindow
        if ($null -eq $process) { throw "$Label Chromium did not start." }
        $finished = $process.WaitForExit($Timeout * 1000)
        if (-not $finished) { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue }
        $output = if (Test-Path -LiteralPath $stdout) { [string](Get-Content -LiteralPath $stdout -Raw) } else { '' }
        $errors = if (Test-Path -LiteralPath $stderr) { [string](Get-Content -LiteralPath $stderr -Raw) } else { '' }
        $match = [regex]::Match($output, '<pre id="result">(?<json>.*?)</pre>', [System.Text.RegularExpressions.RegexOptions]::Singleline)
        $webgl = $null
        if ($match.Success) { $webgl = $match.Groups['json'].Value | ConvertFrom-Json }
        $exitCode = $null
        if ($finished -and $null -ne $process) { $exitCode = $process.ExitCode }
        $stderrTail = ''
        if ($errors.Length -gt 0) { $stderrTail = $errors.Substring([Math]::Max(0, $errors.Length - 2000)) }
        return [ordered]@{ executable = $Executable; completed = $finished; exit_code = $exitCode; webgl = $webgl; stderr_tail = $stderrTail }
    } finally {
        Remove-Item -LiteralPath $directory -Recurse -Force -ErrorAction SilentlyContinue
    }
}

try {
    if ($env:OS -ne 'Windows_NT') { throw 'Run this validator on Windows.' }
    $hyperframes = Invoke-WebGlProbe (Find-Browser (Join-Path $AtomRoot 'browsers\hyperframes') 'HyperFrames') 'HyperFrames' $TimeoutSeconds
    $playwrightExecutable = Find-Browser (Join-Path $AtomRoot 'browsers\playwright') 'Playwright'
    $playwright = if ($playwrightExecutable) { Invoke-WebGlProbe $playwrightExecutable 'Playwright' $TimeoutSeconds } else { $null }
    [ordered]@{ schema = 'atom.hyperframes-gpu-validation/v2'; hyperframes = $hyperframes; playwright = $playwright; same_renderer = if ($playwright -and $hyperframes.webgl -and $playwright.webgl) { $hyperframes.webgl.renderer -eq $playwright.webgl.renderer } else { $null } } | ConvertTo-Json -Depth 6
} catch {
    Write-Error ("GPU validator failed at line {0}: {1}" -f $_.InvocationInfo.ScriptLineNumber, $_.Exception.Message)
}
