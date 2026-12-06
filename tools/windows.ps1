param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Install', 'Models', 'Start', 'Stop', 'Update', 'Backup')]
    [string]$Action,
    [switch]$Gpu,
    [switch]$Https,
    [switch]$SkipModels,
    [switch]$SkipBandit,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$repository = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repository
$compose = @('compose', '-f', 'docker-compose.yml')
if ($Gpu) { $compose += @('-f', 'docker-compose.gpu.yml') }
if ($Https) { $compose += @('-f', 'docker-compose.https.yml') }

function Invoke-Docker([string[]]$Arguments) {
    & $docker @Arguments | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "Docker command failed with exit code $LASTEXITCODE." }
}

function Invoke-Compose([string[]]$Arguments) {
    Invoke-Docker ($compose + $Arguments)
}

function New-DatabasePassword {
    $buffer = [byte[]]::new(32)
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($buffer) } finally { $rng.Dispose() }
    return [BitConverter]::ToString($buffer).Replace('-', '').ToLowerInvariant()
}

function Initialize-Environment {
    if (Test-Path -LiteralPath '.env') { return }

    $email = (Read-Host 'Enter the initial administrator email').Trim()
    if ($email -notmatch '^[^\s@]+@[^\s@]+\.[^\s@]+$') { throw 'Enter a valid email address.' }
    $secret = Read-Host 'Enter the initial administrator password (at least 12 characters)' -AsSecureString
    if ($secret.Length -lt 12) { throw 'The administrator password must have at least 12 characters.' }
    $secretHandle = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
    try {
        $password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($secretHandle)
        $escaped = $password.Replace('\', '\\').Replace('"', '\"').Replace('$', '$$')
        $settings = [IO.File]::ReadAllText((Join-Path $repository '.env.example'))
        $settings = $settings.Replace('replace-db-admin-password', (New-DatabasePassword))
        $settings = $settings.Replace('replace-db-app-password', (New-DatabasePassword))
        $settings = [regex]::Replace($settings, '(?m)^ADMIN_EMAIL=\r?$', [Text.RegularExpressions.MatchEvaluator]{
            "ADMIN_EMAIL='$($email.Replace("'", "\'"))'"
        })
        $settings = $settings.Replace('ADMIN_PASSWORD=', ('ADMIN_PASSWORD="' + $escaped + '"'))
        [IO.File]::WriteAllText((Join-Path $repository '.env'), $settings, [Text.UTF8Encoding]::new($false))
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($secretHandle)
        $secret.Dispose()
    }
}

function Install-Models {
    $null = New-Item -ItemType Directory -Path 'models' -Force
    $settings = Get-Content -LiteralPath '.env'
    $configuredModel = $settings | Where-Object { $_ -match '^OLLAMA_MODEL=' } | Select-Object -First 1
    $model = if ($env:OLLAMA_MODEL) { $env:OLLAMA_MODEL } elseif ($configuredModel) {
        $configuredModel.Substring('OLLAMA_MODEL='.Length).Trim().Trim('"').Trim("'")
    } else { 'qwen2.5:7b' }
    if ($model -notmatch '^[a-zA-Z0-9][a-zA-Z0-9_.:/-]+$' -or $model -match '[:-]cloud$') {
        throw 'OLLAMA_MODEL must name a downloadable local model.'
    }

    Invoke-Compose @('up', '-d', '--wait', 'ollama')
    Invoke-Compose @('exec', '-T', 'ollama', 'ollama', 'pull', $model)
    $arguments = @('--profile', 'tools', 'run', '--build', '--rm', '--no-deps', '-T')
    if ($env:HF_TOKEN) { $arguments += @('-e', 'HF_TOKEN') }
    $arguments += 'models'
    if ($SkipBandit) { $arguments += '--skip-bandit' }
    Invoke-Compose $arguments
}

function Get-SiteAddress {
    $scheme = if ($Https) { 'https' } else { 'http' }
    $defaultPort = if ($Https) { '443' } else { '8765' }
    $variable = if ($Https) { 'HTTPS_PORT' } else { 'HTTP_PORT' }
    $configuredPort = [Environment]::GetEnvironmentVariable($variable)
    if (-not $configuredPort) {
        $entry = Get-Content -LiteralPath '.env' | Where-Object { $_ -match "^$variable=\d+$" } | Select-Object -First 1
        if ($entry) { $configuredPort = ($entry -split '=', 2)[1] }
    }
    $port = if ($configuredPort) { $configuredPort } else { $defaultPort }
    if ($Https) {
        $configuredOrigins = [Environment]::GetEnvironmentVariable('PUBLIC_ORIGINS')
        if (-not $configuredOrigins) {
            $entry = Get-Content -LiteralPath '.env' | Where-Object { $_ -match '^PUBLIC_ORIGINS=' } | Select-Object -First 1
            if ($entry) { $configuredOrigins = ($entry -split '=', 2)[1].Trim().Trim('"').Trim("'") }
        }
        $origin = ($configuredOrigins -split ',') | ForEach-Object { $_.Trim() } | Where-Object { $_ -match '^https://' } | Select-Object -First 1
        if ($origin) { return $origin }
    }
    $bindAddress = [Environment]::GetEnvironmentVariable('HTTP_BIND')
    if (-not $Https -and -not $bindAddress) {
        $entry = Get-Content -LiteralPath '.env' | Where-Object { $_ -match '^HTTP_BIND=[0-9.]+$' } | Select-Object -First 1
        if ($entry) { $bindAddress = ($entry -split '=', 2)[1] }
    }
    if ($Https -or -not $bindAddress -or $bindAddress -eq '0.0.0.0') { $bindAddress = '127.0.0.1' }
    return "${scheme}://${bindAddress}:$port"
}

function Save-ComposeOutput([string[]]$Arguments, [string]$Destination) {
    # PowerShell 5 redirects native stdout as text. Copy the underlying stream instead.
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $docker
    $info.Arguments = ($compose + $Arguments) -join ' '
    $info.WorkingDirectory = $repository
    $info.UseShellExecute = $false
    $info.RedirectStandardOutput = $true
    $file = [IO.File]::Open($Destination, [IO.FileMode]::CreateNew)
    try {
        $process = [Diagnostics.Process]::Start($info)
        try {
            $process.StandardOutput.BaseStream.CopyTo($file)
            $process.WaitForExit()
            if ($process.ExitCode -ne 0) { throw "Backup command failed with exit code $($process.ExitCode)." }
        } finally { $process.Dispose() }
    } finally { $file.Dispose() }
}

function Backup-Deployment {
    $running = @(& $docker @compose ps --services --status running)
    if ($LASTEXITCODE -ne 0) { throw 'Could not inspect running services.' }
    if ($running -notcontains 'mysql') { throw 'Start MySQL before creating a backup.' }
    $writers = @($running | Where-Object { $_ -in @('nginx', 'api', 'worker', 'beat', 'maintenance') })
    $name = "vietdub-$([DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss'))-$([Guid]::NewGuid().ToString('N').Substring(0,8))"
    $directory = Join-Path $repository "backups\$name.partial"
    $null = New-Item -ItemType Directory -Path $directory
    try {
        if ($writers) { Invoke-Compose (@('stop') + $writers) }
        Save-ComposeOutput @('exec', '-T', 'mysql', 'sh', '/opt/vietdub/mysql-dump.sh') (Join-Path $directory 'database.sql')
        Save-ComposeOutput @('run', '--rm', '--no-deps', '-T', '--entrypoint', 'tar', 'api', '-C', '/srv/vietdub/data', '-czf', '-', '.') (Join-Path $directory 'media.tar.gz')
        Rename-Item -LiteralPath $directory -NewName $name
        Write-Host "Database and media backup: backups\$name"
    } finally {
        if ($writers) { Invoke-Compose (@('start') + $writers) }
    }
}

try {
    $docker = Get-Command docker -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
    if (-not $docker) { throw 'Install Docker Desktop with the WSL2 backend. See README.md.' }
    $engine = & $docker info --format '{{.OSType}}'
    if ($LASTEXITCODE -ne 0 -or $engine -ne 'linux') { throw 'Start Docker Desktop in Linux-container mode.' }
    Invoke-Docker @('compose', 'version')

    if ($Action -eq 'Install') { Initialize-Environment }
    if (-not (Test-Path -LiteralPath '.env')) { throw 'Create .env with install.bat first.' }
    Invoke-Compose @('config', '--quiet')

    switch ($Action) {
        'Install' {
            Invoke-Compose @('build')
            if (-not $SkipModels) { Install-Models }
            Write-Host 'Setup finished. Run start.bat with the same -Gpu and -Https options.'
        }
        'Models' { Install-Models }
        'Start' {
            Invoke-Compose @('up', '-d', '--wait')
            $url = Get-SiteAddress
            Write-Host $url
            if (-not $NoBrowser) { Start-Process $url }
        }
        'Stop' { Invoke-Compose @('stop') }
        'Update' {
            Invoke-Compose @('pull', 'mysql', 'redis', 'ollama', 'nginx')
            Invoke-Compose @('build', '--pull')
            Invoke-Compose @('up', '-d', '--wait')
        }
        'Backup' { Backup-Deployment }
    }
} catch {
    Write-Error $_ -ErrorAction Continue
    exit 1
}
