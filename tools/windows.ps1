param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Install', 'Models', 'Start', 'Stop', 'Update', 'Backup')]
    [string]$Action,
    [switch]$Cpu,
    [switch]$Cuda,
    [switch]$Diarization,
    [switch]$Piper,
    [switch]$SkipBandit,
    [switch]$BanditOnly,
    [switch]$TtsOnly,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$repository = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repository
$venv = Join-Path $repository '.venv\Scripts\python.exe'
$pythonCheck = "import platform, sys; raise SystemExit(sys.version_info[:2] != (3, 11) or platform.machine().lower() not in ('amd64', 'x86_64'))"

function Update-ExecutablePath {
    $env:Path = (@(
        $env:Path
        [Environment]::GetEnvironmentVariable('Path', 'Machine')
        [Environment]::GetEnvironmentVariable('Path', 'User')
        "$env:LOCALAPPDATA\Microsoft\WinGet\Links"
        "$env:ProgramFiles\WinGet\Links"
        "$env:LOCALAPPDATA\Programs\Ollama"
        "$env:ProgramFiles\NVIDIA Corporation\NVSMI"
    ) | Where-Object { $_ }) -join ';'
}

function Find-Executable([string]$Name) {
    Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1 -ExpandProperty Source
}

function Invoke-Checked([string]$Executable, [string[]]$Arguments) {
    & $Executable @Arguments | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "$(Split-Path -Leaf $Executable) failed with exit code $LASTEXITCODE." }
}

function Install-Package([string]$Id) {
    $winget = Find-Executable 'winget.exe'
    if (-not $winget) { throw "Missing $Id. Install Microsoft App Installer or the official package from README.md." }
    Invoke-Checked $winget @('install', '--exact', '--id', $Id, '--source', 'winget',
        '--accept-source-agreements', '--accept-package-agreements', '--disable-interactivity')
    Update-ExecutablePath
}

function Require-Executable([string]$Name, [string]$Id) {
    $command = Find-Executable $Name
    if (-not $command) {
        Install-Package $Id
        $command = Find-Executable $Name
    }
    if (-not $command) { throw "Missing $Name. Check PATH after installation." }
    return $command
}

function Find-OrInstall-OptionalTool([string]$Name, [string]$Id) {
    try {
        return (Require-Executable $Name $Id)
    } catch {
        Write-Warning "${Name}: $_. VietDub Studio can still open its diagnostics page."
    }
}

function Find-Python311 {
    $launcher = Find-Executable 'py.exe'
    if ($launcher) {
        try {
            $null = & $launcher -3.11-64 -c $pythonCheck 2>$null
            if ($LASTEXITCODE -eq 0) { return (& $launcher -3.11-64 -c 'import sys;print(sys.executable)') }
        } catch {}
    }
    $candidates = @("$env:LOCALAPPDATA\Programs\Python\Python311\python.exe", (Find-Executable 'python.exe'))
    foreach ($candidate in $candidates) {
        if ($candidate -and $candidate -notlike '*\WindowsApps\*' -and (Test-Path -LiteralPath $candidate)) {
            try {
                $null = & $candidate -c $pythonCheck 2>$null
                if ($LASTEXITCODE -eq 0) { return $candidate }
            } catch {}
        }
    }
}

function Select-TorchVariant {
    if ($Cpu -and $Cuda) { throw 'Choose either -Cpu or -Cuda.' }
    if ($Cpu) { return 'cpu' }
    $smi = Find-Executable 'nvidia-smi.exe'
    if ($smi) {
        try {
            $firstDriver = & $smi --query-gpu=driver_version --format=csv,noheader | Select-Object -First 1
            if ($LASTEXITCODE -eq 0 -and $firstDriver -and [version]$firstDriver.Trim() -ge [version]'560.76') { return 'cu126' }
        } catch {}
    }
    if ($Cuda) { throw 'CUDA 12.6 requires an NVIDIA GPU with Windows driver 560.76 or newer.' }
    return 'cpu'
}

function Write-ApplicationShortcut {
    $pythonw = Join-Path $repository '.venv\Scripts\pythonw.exe'
    if (-not (Test-Path -LiteralPath $pythonw)) { throw 'Missing pythonw.exe in .venv. Reinstall Python 3.11 for Windows.' }
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut((Join-Path $repository 'VietDub Studio.lnk'))
    $shortcut.TargetPath = $pythonw
    $shortcut.Arguments = '"' + (Join-Path $repository 'start.pyw') + '"'
    $shortcut.WorkingDirectory = $repository
    $shortcut.Description = 'Open VietDub Studio'
    $shortcut.Save()
}

function Install-Website {
    $variant = Select-TorchVariant
    $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($repository))
    $minGiB = if ($variant -eq 'cu126') { 18 } else { 6 }
    if ($drive.AvailableFreeSpace -lt ($minGiB * 1GB)) { throw "Installation needs at least $minGiB GiB free on the project drive." }
    $python = Find-Python311
    if (-not $python) {
        Install-Package 'Python.Python.3.11'
        $python = Find-Python311
    }
    if (-not $python) { throw 'Python 3.11 x64 is required.' }
    Invoke-Checked $python @('--version')
    if (-not (Test-Path -LiteralPath $venv)) { Invoke-Checked $python @('-m', 'venv', '.venv') }
    Invoke-Checked $venv @('-c', $pythonCheck)

    $pytorch = '2.8.0+' + $variant
    Invoke-Checked $venv @('-m', 'pip', 'install', '--index-url', "https://download.pytorch.org/whl/$variant", "torch==$pytorch", "torchaudio==$pytorch")
    Invoke-Checked $venv @('-m', 'pip', 'install', '-r', 'requirements.txt')
    Invoke-Checked $venv @('-m', 'pip', 'check')
    Invoke-Checked $venv @('-c', "import torch, torchaudio, ctranslate2; from backend.system import prepare_cuda_dlls, cuda_device_count; prepare_cuda_dlls(); print('PyTorch', torch.__version__, 'TorchAudio', torchaudio.__version__, 'CUDA', torch.version.cuda, 'GPU', torch.cuda.is_available(), 'CTranslate2 CUDA devices', cuda_device_count())")
    if (-not (Test-Path -LiteralPath '.env')) {
        Copy-Item -LiteralPath '.env.example' -Destination '.env'
        Write-Host 'Created .env. Set the MySQL and admin credentials according to README.md.'
    }
    $ffmpeg = Find-OrInstall-OptionalTool 'ffmpeg.exe' 'Gyan.FFmpeg'
    $ffprobe = Find-Executable 'ffprobe.exe'
    $null = Find-OrInstall-OptionalTool 'ollama.exe' 'Ollama.Ollama'
    try {
        if ($ffmpeg) {
            Invoke-Checked $ffmpeg @('-version')
            $filters = & $ffmpeg -hide_banner -filters
            if ($LASTEXITCODE -ne 0 -or -not ($filters -match '\bsubtitles\b') -or -not ($filters -match '\balimiter\b')) {
                Write-Warning 'Use a full FFmpeg build with libass subtitles and alimiter for all export features.'
            }
            $encoders = & $ffmpeg -hide_banner -encoders
            if ($LASTEXITCODE -ne 0 -or -not ($encoders -match '\blibx264\b')) { Write-Warning 'FFmpeg needs libx264 for video re-encoding.' }
        }
        if ($ffprobe) { Invoke-Checked $ffprobe @('-version') }
    } catch {
        Write-Warning "Optional processing tool check: $_"
    }
    Invoke-Checked $venv @('-m', 'tools.desktop', 'check')
    Write-ApplicationShortcut
    Write-Host 'Python environment installed. Open VietDub Studio.lnk to start the application.'
}

try {
    Update-ExecutablePath
    if ($Action -ne 'Install' -and -not (Test-Path -LiteralPath $venv)) { throw 'Run install.bat first.' }
    switch ($Action) {
        'Install' { Install-Website }
        'Models' {
            $arguments = @('-m', 'tools.models_setup')
            if ($Diarization) { $arguments += '--diarization' }
            if ($Piper) { $arguments += '--piper' }
            if ($SkipBandit) { $arguments += '--skip-bandit' }
            if ($BanditOnly) { $arguments += '--bandit-only' }
            if ($TtsOnly) { $arguments += '--tts-only' }
            Invoke-Checked $venv $arguments
        }
        'Start' {
            $arguments = @('-m', 'tools.desktop', 'start')
            if ($NoBrowser) { $arguments += '--no-browser' }
            Invoke-Checked $venv $arguments
        }
        'Stop' { Invoke-Checked $venv @('-m', 'tools.desktop', 'stop') }
        'Update' {
            $previousWindow = & $venv -c "from tools.desktop import current_instance; active = current_instance(); print(active.get('window_status', 'idle') if active else 'stopped')"
            if ($LASTEXITCODE -ne 0) { throw 'Could not inspect the managed instance.' }
            Invoke-Checked $venv @('-m', 'tools.desktop', 'stop')
            Install-Website
            if ($previousWindow -ne 'stopped') {
                $arguments = @('-m', 'tools.desktop', 'start')
                if ($previousWindow -notin @('open', 'opening')) { $arguments += '--no-browser' }
                Invoke-Checked $venv $arguments
            }
        }
        'Backup' { Invoke-Checked $venv @('-m', 'tools.desktop', 'backup') }
    }
} catch {
    Write-Error $_ -ErrorAction Continue
    exit 1
}
