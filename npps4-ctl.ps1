#!/usr/bin/env pwsh
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

function Show-Usage {
    @'
Usage: npps4-ctl.ps1 start [-UseTemporaryUrl|--use-temporary-url]
                          [-ConfigUrl|--config-url URL] [-Build|--build]
       npps4-ctl.ps1 stop
       npps4-ctl.ps1 restart [-UseTemporaryUrl|--use-temporary-url]
       npps4-ctl.ps1 status
       npps4-ctl.ps1 url
       npps4-ctl.ps1 logs [npps4|admin-api|config-watcher|image-updater|web-watcher|caddy|tunnel] [-Follow|-f|--follow]

Start and restart always pull service images and build with updated base images.
-Build/--build is accepted for compatibility; building is already enabled by default.
'@
}

function Invoke-Compose {
    & docker compose @args
    if ($LASTEXITCODE -ne 0) {
        throw "Docker Compose exited with code $LASTEXITCODE."
    }
}

function Invoke-ActiveCompose {
    if ($temporaryUrl) {
        Invoke-Compose --profile temp-tunnel @args
    } else {
        Invoke-Compose @args
    }
}

function Assert-EnvFile {
    if (-not (Test-Path -LiteralPath '.env' -PathType Leaf)) {
        throw 'Create .env from .env.example and set SERVER_IMAGE, CONFIG_URL, and WEB_MANIFEST_URL.'
    }
}

function Test-TunnelReadyLog([string]$ContainerId, [string]$PublicUrl) {
    $ErrorActionPreference = 'SilentlyContinue'
    $output = & docker logs $ContainerId 2>$null
    return ($LASTEXITCODE -eq 0 -and $output -ccontains "[tunnel] Public URL ready at $PublicUrl")
}

function Get-TunnelUrl([string]$ExpectedContainerId) {
    try {
        $publicUrl = Get-Content -LiteralPath 'runtime/tunnel-url.txt' -Raw -ErrorAction Stop
        $state = Get-Content -LiteralPath 'runtime/tunnel-state.json' -Raw -ErrorAction Stop | ConvertFrom-Json
    } catch {
        return
    }
    if ($null -ne $publicUrl) {
        $publicUrl = $publicUrl.TrimEnd([char[]]"`r`n")
        if ($publicUrl -cmatch '^https://[a-z0-9-]+\.trycloudflare\.com$' -and
            $state.status -ceq 'ready' -and $state.url -ceq $publicUrl) {
            if ($ExpectedContainerId) {
                if ($null -ne $state.container_id) {
                    if ($state.container_id -cne $ExpectedContainerId.Substring(0, 12)) {
                        return
                    }
                } elseif (-not (Test-TunnelReadyLog $ExpectedContainerId $publicUrl)) {
                    # Older images announce readiness in their own container log.
                    return
                }
            }
            return $publicUrl
        }
    }
}

function Clear-TunnelUrl {
    if (Test-Path -LiteralPath 'runtime/tunnel-url.txt' -PathType Leaf) {
        Remove-Item -LiteralPath 'runtime/tunnel-url.txt' -Force
    }
}

function Get-TunnelReadyTimeout {
    $composeEnvironment = Invoke-Compose --profile temp-tunnel config --environment
    foreach ($line in $composeEnvironment) {
        if ($line -cmatch '^TUNNEL_READY_TIMEOUT=(.*)$') {
            $timeout = $Matches[1]
            if ($timeout) {
                if ($timeout -notmatch '^(0|[1-9][0-9]{0,8})$') {
                    throw 'TUNNEL_READY_TIMEOUT must be a nonnegative whole number.'
                }
                return [int]$timeout
            }
            break
        }
    }
    return 45
}

function Wait-Tunnel([int]$Timeout, [string]$ExpectedContainerId) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    do {
        $publicUrl = Get-TunnelUrl $ExpectedContainerId
        if ($publicUrl) {
            "Temporary public URL: $publicUrl"
            "Client configuration URL: $publicUrl/server_info.json"
            "Admin URL: $publicUrl/admin/"
            'Saved to: ./runtime/tunnel-url.txt'
            return
        }
        $exited = Invoke-Compose --profile temp-tunnel ps --status exited --services tunnel
        if ($exited -contains 'tunnel') {
            throw 'The tunnel exited. Run npps4-ctl.ps1 logs tunnel.'
        }
        if ($clock.Elapsed.TotalSeconds -ge $Timeout) {
            throw "The tunnel was not ready after $Timeout seconds. Run npps4-ctl.ps1 logs tunnel."
        }
        Start-Sleep -Seconds 1
    } while ($true)
}

function Show-StatusFile([string]$Label, [string]$Path) {
    if (Test-Path -LiteralPath $Path -PathType Leaf) {
        $content = Get-Content -LiteralPath $Path -Raw
        if ($null -ne $content) {
            "${Label}: $($content.Trim())"
        }
    }
}

function Stop-Stack {
    Invoke-Compose --profile temp-tunnel stop
    Clear-TunnelUrl
}

function Prepare-Images {
    '[npps4-ctl] Pulling service images...'
    Invoke-ActiveCompose pull --policy always --ignore-buildable
    '[npps4-ctl] Building auxiliary images with updated base images...'
    Invoke-ActiveCompose build --pull
    if (Test-Path -LiteralPath 'config/config.toml' -PathType Leaf) {
        '[npps4-ctl] Validating the candidate server image...'
        Invoke-ActiveCompose run --rm --no-deps --pull never -T image-updater --validate-startup
    }
}

function Start-Stack([bool]$RestartRequested = $false) {
    Assert-EnvFile
    Invoke-ActiveCompose config --quiet
    if ($temporaryUrl) {
        $timeout = Get-TunnelReadyTimeout
    }
    foreach ($directory in 'data', 'keys', 'config', 'runtime') {
        [void][IO.Directory]::CreateDirectory((Join-Path $PSScriptRoot $directory))
    }
    Prepare-Images

    if ($RestartRequested) {
        Stop-Stack
    }
    if ($temporaryUrl) {
        $previousContainer = Invoke-Compose --profile temp-tunnel ps --status running --quiet tunnel
        if (-not $previousContainer) {
            Clear-TunnelUrl
        }
    } else {
        Invoke-Compose --profile temp-tunnel stop tunnel
        Clear-TunnelUrl
    }

    Invoke-ActiveCompose up -d --no-build --pull never
    if ($temporaryUrl) {
        $currentContainer = Invoke-Compose --profile temp-tunnel ps --all --quiet tunnel
        if (-not $currentContainer) {
            throw 'The tunnel container is missing. Run npps4-ctl.ps1 logs tunnel.'
        }
        $expectedContainer = ''
        if ($previousContainer -and $currentContainer -cne $previousContainer) {
            $expectedContainer = $currentContainer
        }
        Wait-Tunnel $timeout $expectedContainer
    }
}

$command = $args[0]
if ($command -in @('-h', '--help', 'help')) {
    Show-Usage
    exit 0
}
if ($command -cnotin @('start', 'stop', 'restart', 'status', 'url', 'logs')) {
    [Console]::Error.WriteLine('Specify a valid command.')
    [Console]::Error.WriteLine((Show-Usage))
    exit 2
}

# Parse raw arguments so PowerShell and POSIX spellings use the same rules.
$temporaryUrl = $false
$followLogs = $false
$service = $null
$overrides = @{}
try {
    for ($index = 1; $index -lt $args.Count; $index++) {
        $argument = $args[$index]
        switch -Regex ("$command/$argument") {
            '^(start|restart)/(-UseTemporaryUrl|--use-temporary-url)$' { $temporaryUrl = $true }
            '^start/(-Build|--build)$' { } # Compatibility flag: every start now builds images.
            '^start/(-ConfigUrl|--config-url)$' {
                $index++
                if ($index -ge $args.Count -or -not $args[$index] -or $args[$index] -like '-*') {
                    throw "$argument requires a value."
                }
                $overrides['CONFIG_URL'] = $args[$index]
            }
            '^logs/(-Follow|--follow|-f)$' { $followLogs = $true }
            '^logs/(npps4|admin-api|config-watcher|image-updater|web-watcher|caddy|tunnel)$' {
                if ($service) {
                    throw 'Specify at most one service for logs.'
                }
                $service = $Matches[1].ToLowerInvariant()
            }
            default { throw "Unexpected argument for '$command'. See --help." }
        }
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    [Console]::Error.WriteLine((Show-Usage))
    exit 2
}

$previousEnvironment = @{}
Push-Location -LiteralPath $PSScriptRoot
try {
    foreach ($name in $overrides.Keys) {
        $previousEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $overrides[$name], 'Process')
    }

    if ($command -ne 'url') {
        if (-not (Get-Command docker -CommandType Application -ErrorAction SilentlyContinue)) {
            throw 'Docker with the Docker Compose plugin is required.'
        }
        & docker compose version *> $null
        if ($LASTEXITCODE -ne 0) {
            throw 'Docker with the Docker Compose plugin is required.'
        }
    }

    switch ($command) {
        'start' { Start-Stack }
        'stop' { Stop-Stack }
        'restart' { Start-Stack -RestartRequested $true }
        'status' {
            Invoke-Compose --profile temp-tunnel ps -a
            Show-StatusFile 'Server image revision' 'runtime/server-image-revision.txt'
            Show-StatusFile 'Image update status' 'runtime/image-update-status.json'
            Show-StatusFile 'Config updated' 'runtime/config-updated.txt'
            Show-StatusFile 'Config update status' 'runtime/config-status.json'
            Show-StatusFile 'Web revision' 'runtime/web-revision.txt'
            Show-StatusFile 'Web deploy status' 'runtime/web-deploy-status.json'
            $publicUrl = Get-TunnelUrl
            if ($publicUrl) {
                "Temporary public URL: $publicUrl"
                "Admin URL: $publicUrl/admin/"
            }
        }
        'url' {
            $publicUrl = Get-TunnelUrl
            if (-not $publicUrl) {
                throw 'A temporary tunnel URL is not ready.'
            }
            $publicUrl
        }
        'logs' {
            $composeArguments = @('--profile', 'temp-tunnel', 'logs')
            if ($followLogs) {
                $composeArguments += '--follow'
            }
            if ($service) {
                $composeArguments += $service
            }
            Invoke-Compose @composeArguments
        }
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    foreach ($name in $previousEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previousEnvironment[$name], 'Process')
    }
    Pop-Location
}
exit 0
