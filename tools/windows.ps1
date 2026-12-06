param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Install', 'Models', 'Start')]
    [string]$Action,
    [switch]$Cuda,
    [switch]$Diarization,
    [switch]$Piper,
    [switch]$SkipBandit,
    [string]$BanditFile,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$repository = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repository
$venv = Join-Path $repository '.venv\Scripts\python.exe'
$site = 'http://127.0.0.1:8765'

function Update-ExecutablePath {
    $env:Path = (@(
        $env:Path
        [Environment]::GetEnvironmentVariable('Path', 'Machine')
        [Environment]::GetEnvironmentVariable('Path', 'User')
        "$env:LOCALAPPDATA\Microsoft\WinGet\Links"
        "$env:ProgramFiles\WinGet\Links"
        "$env:LOCALAPPDATA\Programs\Ollama"
        "$env:ProgramFiles\eSpeak NG"
        "$env:ProgramFiles\eSpeak-NG"
    ) | Where-Object { $_ }) -join ';'
}

function Find-Executable([string]$Name) {
    Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1 -ExpandProperty Source
}

function Invoke-Checked([string]$Executable, [string[]]$Arguments) {
    & $Executable @Arguments | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "$(Split-Path -Leaf $Executable) failed (exit code $LASTEXITCODE)."
    }
}

function Install-Package([string]$Id) {
    $winget = Find-Executable 'winget.exe'
    if (-not $winget) {
        throw "Missing $Id. Install App Installer from Microsoft Store or follow README.md, then rerun install.bat."
    }
    Invoke-Checked $winget @('install', '--exact', '--id', $Id, '--source', 'winget',
        '--accept-source-agreements', '--accept-package-agreements', '--disable-interactivity')
    Update-ExecutablePath
}

function Require-MediaTool([string]$Name, [string]$Override, [bool]$Install) {
    if ($Override) {
        $executable = Find-Executable $Override
        if (-not $executable) { throw "The configured $Name executable could not be found." }
        return $executable
    }
    return (Require-Executable $Name 'Gyan.FFmpeg' $Install)
}

function Require-Executable([string]$Name, [string]$PackageId, [bool]$Install) {
    $executable = Find-Executable $Name
    if (-not $executable -and $Install) {
        Install-Package $PackageId
        $executable = Find-Executable $Name
    }
    if (-not $executable) {
        throw "Missing $Name ($PackageId). Check PATH or reopen the terminal after installation."
    }
    return $executable
}

function Find-Python311 {
    $check = "import platform, sys; raise SystemExit(sys.version_info[:2] != (3, 11) or platform.machine().lower() not in ('amd64', 'x86_64'))"
    $launcher = Find-Executable 'py.exe'
    if ($launcher) {
        try {
            $null = & $launcher -3.11-64 -c $check 2>$null
            if ($LASTEXITCODE -eq 0) {
                return (& $launcher -3.11-64 -c 'import sys;print(sys.executable)')
            }
        } catch {}
    }
    $candidates = @("$env:LOCALAPPDATA\Programs\Python\Python311\python.exe", (Find-Executable 'python.exe'))
    foreach ($candidate in $candidates) {
        if ($candidate -and $candidate -notlike '*\WindowsApps\*' -and (Test-Path -LiteralPath $candidate)) {
            try {
                $null = & $candidate -c $check 2>$null
                if ($LASTEXITCODE -eq 0) { return $candidate }
            } catch {}
        }
    }
}

function Assert-FreeSpace([string]$Path, [int]$MinGiB) {
    $fullPath = [IO.Path]::GetFullPath($Path)
    $root = [IO.Path]::GetPathRoot($fullPath)
    $drive = [IO.DriveInfo]::new($root)
    if ($drive.AvailableFreeSpace -lt ($MinGiB * 1GB)) {
        throw "Need at least $MinGiB GiB free on $root for this step."
    }
}

function Test-LocalEndpoint([string]$Url) {
    try {
        $null = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2
        return $true
    } catch {
        return $false
    }
}

function Start-LocalOllama([string]$Executable) {
    if (-not $env:OLLAMA_URL) {
        $env:OLLAMA_URL = 'http://127.0.0.1:11434'
    }
    $uri = [Uri]$env:OLLAMA_URL
    if (-not $uri.IsAbsoluteUri -or -not $uri.IsLoopback -or $uri.Scheme -ne 'http' -or
            $uri.AbsolutePath -ne '/' -or $uri.Query -or $uri.Fragment -or $uri.UserInfo) {
        throw 'OLLAMA_URL must be a local HTTP origin, such as http://127.0.0.1:11434.'
    }
    $env:OLLAMA_URL = $uri.GetLeftPart([UriPartial]::Authority)
    $env:OLLAMA_HOST = $uri.Authority
    $tags = "$env:OLLAMA_URL/api/tags"
    if (Test-LocalEndpoint $tags) { return }

    $env:OLLAMA_NO_CLOUD = '1'
    $process = Start-Process -FilePath $Executable -ArgumentList 'serve' -PassThru -WindowStyle Hidden
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        if (Test-LocalEndpoint $tags) { return $process }
        if ($process.HasExited) { break }
        Start-Sleep -Seconds 1
    }
    if (-not $process.HasExited) {
        Stop-Process -Id $process.Id -ErrorAction SilentlyContinue
    }
    throw "Ollama did not answer at $tags. Try 'ollama serve' to see its startup error."
}

function Install-Website {
    Assert-FreeSpace $repository $(if ($Cuda) { 18 } else { 6 })
    $python = Find-Python311
    if (-not $python) {
        Install-Package 'Python.Python.3.11'
        $python = Find-Python311
    }
    if (-not $python) { throw 'Python 3.11 x64 is required. See README.md.' }
    Invoke-Checked $python @('--version')

    $node = Require-Executable 'node.exe' 'OpenJS.NodeJS.LTS' $true
    & $node -e "const [major, minor] = process.versions.node.split('.').map(Number); process.exit(major > 22 || (major === 22 && minor >= 12) ? 0 : 1)"
    if ($LASTEXITCODE -ne 0) { throw 'Update Node.js to 22.12 or a later supported LTS release.' }
    Invoke-Checked $node @('--version')
    $npm = Require-Executable 'npm.cmd' 'OpenJS.NodeJS.LTS' $false
    $ffmpeg = Require-MediaTool 'ffmpeg.exe' $env:FFMPEG_PATH $true
    $ffprobe = Require-MediaTool 'ffprobe.exe' $env:FFPROBE_PATH $false
    $ollama = Require-Executable 'ollama.exe' 'Ollama.Ollama' $true
    $espeak = Require-Executable 'espeak-ng.exe' 'eSpeak-NG.eSpeak-NG' $true
    if (-not $SkipBandit) { $null = Require-Executable 'git.exe' 'Git.Git' $true }
    Invoke-Checked $ffmpeg @('-version')
    Invoke-Checked $ffprobe @('-version')
    Invoke-Checked $ollama @('--version')
    Invoke-Checked $espeak @('--version')

    if (-not (Test-Path -LiteralPath $venv)) {
        Invoke-Checked $python @('-m', 'venv', '.venv')
    }
    Invoke-Checked $venv @('-m', 'pip', 'install', '-r', 'requirements.txt')
    $torchIndex = if ($Cuda) { 'https://download.pytorch.org/whl/cu126' } else { 'https://download.pytorch.org/whl/cpu' }
    $torchSuffix = if ($Cuda) { '+cu126' } else { '+cpu' }
    if (-not $SkipBandit -or $Diarization) {
        Invoke-Checked $venv @('-m', 'pip', 'install', '--index-url', $torchIndex, "torch==2.8.0$torchSuffix", "torchaudio==2.8.0$torchSuffix")
        Invoke-Checked $venv @('-c', "import torch; print(f'PyTorch {torch.__version__}; CUDA available: {torch.cuda.is_available()}')")
    }
    if (-not $SkipBandit) { Invoke-Checked $venv @('-m', 'pip', 'install', '-r', 'requirements-separation.txt') }
    if ($Diarization) {
        Invoke-Checked $venv @('-m', 'pip', 'install', '-r', 'requirements-diarization.txt')
    }
    Invoke-Checked $venv @('-m', 'pip', 'check')

    Push-Location -LiteralPath (Join-Path $repository 'frontend')
    try {
        Invoke-Checked $npm @('ci')
        Invoke-Checked $npm @('run', 'build')
    } finally {
        Pop-Location
    }
    Write-Host 'Install finished. Next run download_models.bat, then start.bat.'
}

function Install-BanditModel {
    $root = Join-Path $repository 'models\bandit-v2'
    $null = New-Item -ItemType Directory -Path $root -Force
    $source = if ($env:VIDEO_TRANSLATOR_BANDIT_SOURCE) { $env:VIDEO_TRANSLATOR_BANDIT_SOURCE } else { Join-Path $root 'source' }
    $revision = 'd5563d9031e95fdaa3e5a73d5020b9a0df61adb6'
    if (-not $env:VIDEO_TRANSLATOR_BANDIT_SOURCE) {
        $git = Require-Executable 'git.exe' 'Git.Git' $false
        if (-not (Test-Path -LiteralPath $source)) {
            Invoke-Checked $git @('clone', '--no-checkout', '--', 'https://github.com/kwatcharasupat/bandit-v2.git', $source)
            Invoke-Checked $git @('-C', $source, 'checkout', '--detach', $revision)
        }
        if ((& $git -C $source rev-parse HEAD) -ne $revision -or $LASTEXITCODE -ne 0) {
            throw "BandIt source at $source does not match the supported revision $revision. See README.md."
        }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $source 'configs\models\bandit-mus64.yaml') -PathType Leaf)) {
        throw "Missing BandIt configuration in $source. See README.md."
    }

    $checkpoint = if ($env:VIDEO_TRANSLATOR_BANDIT_CHECKPOINT) { $env:VIDEO_TRANSLATOR_BANDIT_CHECKPOINT } else { Join-Path $root 'model.ckpt' }
    if (Test-Path -LiteralPath $checkpoint -PathType Leaf) {
        Write-Host "Using existing BandIt checkpoint: $checkpoint"
        return
    }
    if (-not $BanditFile) {
        throw "BandIt needs the compatible DnR v3 musical-64 checkpoint placed at $checkpoint. Review https://zenodo.org/records/12701995 and README.md. For a standalone .ckpt, rerun with -BanditFile <filename>."
    }
    if ([IO.Path]::GetFileName($BanditFile) -ne $BanditFile -or [IO.Path]::GetExtension($BanditFile) -ne '.ckpt') {
        throw '-BanditFile must be the exact standalone .ckpt filename listed in the official record.'
    }

    $record = Invoke-RestMethod -Uri 'https://zenodo.org/api/records/12701995/files' -TimeoutSec 30
    $entries = @($record.entries | Where-Object key -CEQ $BanditFile)
    if ($entries.Count -ne 1 -or $entries[0].checksum -notmatch '^(md5:[0-9A-Fa-f]{32}|sha256:[0-9A-Fa-f]{64})$') {
        throw 'The selected checkpoint or its checksum is missing from the official record.'
    }
    $entry = $entries[0]
    $algorithm, $hash = $entry.checksum.Split(':', 2)
    $algorithm = $algorithm.ToUpperInvariant()
    $checkpoint = [IO.Path]::GetFullPath($checkpoint)
    Assert-FreeSpace $checkpoint ([Math]::Max(1, [Math]::Ceiling($entry.size / 1GB)))
    $null = New-Item -ItemType Directory -Path (Split-Path -Parent $checkpoint) -Force
    $temporary = "$checkpoint.$([Guid]::NewGuid()).download"
    try {
        $encoded = [Uri]::EscapeDataString($BanditFile)
        Invoke-WebRequest -Uri "https://zenodo.org/records/12701995/files/$encoded`?download=1" -UseBasicParsing -OutFile $temporary -TimeoutSec 900
        if ((Get-FileHash -LiteralPath $temporary -Algorithm $algorithm).Hash -ne $hash -or
                (Get-Item -LiteralPath $temporary).Length -ne $entry.size) {
            throw 'BandIt checkpoint checksum or size did not match the official record.'
        }
        Move-Item -LiteralPath $temporary -Destination $checkpoint
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary }
    }
}

function Download-Models {
    $ollama = Require-Executable 'ollama.exe' 'Ollama.Ollama' $false
    $qwen = if ($env:OLLAMA_MODEL) { $env:OLLAMA_MODEL } else { 'qwen2.5:7b' }
    $whisper = if ($env:WHISPER_MODEL) { $env:WHISPER_MODEL } else { 'small' }
    $ollamaStore = if ($env:OLLAMA_MODELS) { $env:OLLAMA_MODELS } else { Join-Path $env:USERPROFILE '.ollama\models' }
    Assert-FreeSpace $ollamaStore $(if ($qwen -eq 'qwen2.5:7b') { 6 } else { 3 })
    Assert-FreeSpace $repository 3
    $process = Start-LocalOllama $ollama
    try {
        Invoke-Checked $ollama @('pull', $qwen)
    } finally {
        if ($process -and -not $process.HasExited) { Stop-Process -Id $process.Id -ErrorAction SilentlyContinue }
    }

    if (Test-Path -LiteralPath $whisper -PathType Container) {
        Write-Host "Using local Whisper model: $whisper"
    } else {
        Invoke-Checked $venv @('-c', 'from faster_whisper.utils import download_model; import sys; print(download_model(sys.argv[1]))', $whisper)
    }
    if ($Piper) {
        $voicePath = if ($env:PIPER_VOICE_DIR) { $env:PIPER_VOICE_DIR } else { Join-Path $repository 'models\piper' }
        $null = New-Item -ItemType Directory -Path $voicePath -Force
        Invoke-Checked $venv @('-m', 'piper_tts.download_voices', '--data-dir', $voicePath, 'vi_VN-vivos-x_low')
    }
    if ($Diarization) {
        Invoke-Checked $venv @('-c', "import os; from pyannote.audio import Pipeline; model = Pipeline.from_pretrained(os.getenv('PYANNOTE_MODEL', 'pyannote/speaker-diarization-community-1'), token=os.getenv('HF_TOKEN')); raise SystemExit(model is None)")
    }
    if (-not $SkipBandit) { Install-BanditModel }
    Write-Host 'Model download finished. Run start.bat.'
}

function Start-Website {
    if (-not (Test-Path -LiteralPath 'frontend\dist\index.html')) {
        throw 'Missing frontend build. Run install.bat first.'
    }
    $running = $false
    try {
        $running = (Invoke-RestMethod -Uri "$site/openapi.json" -TimeoutSec 2).info.title -eq 'AI Video Translator'
    } catch {}
    if ($running) {
        if (-not $NoBrowser) { Start-Process $site }
        Write-Host "The application is already running at $site."
        return
    }

    $null = Require-MediaTool 'ffmpeg.exe' $env:FFMPEG_PATH $false
    $null = Require-MediaTool 'ffprobe.exe' $env:FFPROBE_PATH $false
    $ollama = Require-Executable 'ollama.exe' 'Ollama.Ollama' $false
    $process = Start-LocalOllama $ollama
    $browserJob = $null
    try {
        if (-not $NoBrowser) {
            $browserJob = Start-Job -ArgumentList $site -ScriptBlock {
                param($site)
                for ($attempt = 0; $attempt -lt 60; $attempt++) {
                    try {
                        $description = Invoke-RestMethod -Uri "$site/openapi.json" -TimeoutSec 2
                        if ($description.info.title -eq 'AI Video Translator') {
                            Start-Process $site
                            break
                        }
                    } catch {}
                    Start-Sleep -Seconds 1
                }
            }
        }
        Write-Host "Starting $site (Ctrl+C to stop)."
        Invoke-Checked $venv @('-m', 'uvicorn', 'backend.main:app', '--host', '127.0.0.1', '--port', '8765')
    } finally {
        if ($browserJob) { Remove-Job -Job $browserJob -Force -ErrorAction SilentlyContinue }
        if ($process -and -not $process.HasExited) { Stop-Process -Id $process.Id -ErrorAction SilentlyContinue }
    }
}

try {
    Update-ExecutablePath
    if ($Action -ne 'Install' -and -not (Test-Path -LiteralPath $venv)) {
        throw 'Run install.bat first.'
    }
    switch ($Action) {
        'Install' { Install-Website }
        'Models' { Download-Models }
        'Start' { Start-Website }
    }
} catch {
    Write-Error $_ -ErrorAction Continue
    exit 1
}
