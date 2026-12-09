#!/usr/bin/env pwsh
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

function Show-Usage {
    @'
Usage: npps4-ctl.ps1 start [-UseTemporaryUrl|--use-temporary-url]
                          [-ConfigUrl|--config-url URL] [-Branch|--branch BRANCH] [-Build|--build]
       npps4-ctl.ps1 stop
       npps4-ctl.ps1 restart [-UseTemporaryUrl|--use-temporary-url]
       npps4-ctl.ps1 status
       npps4-ctl.ps1 url
       npps4-ctl.ps1 logs [npps4|admin-api|web-watcher|caddy|watcher|tunnel] [-Follow|-f|--follow]
'@
}

function Invoke-Compose {
    & docker compose @args
    if ($LASTEXITCODE -ne 0) {
        throw "Docker Compose exited with code $LASTEXITCODE."
    }
}

function Assert-EnvFile {
    if (-not (Test-Path -LiteralPath '.env' -PathType Leaf)) {
        throw 'Create .env from .env.example and set GIT_REPO_URL, CONFIG_URL, and WEB_GIT_REPO_URL.'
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

function Stop-Stack {
    Invoke-Compose --profile temp-tunnel stop
    Clear-TunnelUrl
}

function Start-Stack {
    Assert-EnvFile
    foreach ($directory in 'data', 'keys', 'config', 'runtime') {
        [void][IO.Directory]::CreateDirectory((Join-Path $PSScriptRoot $directory))
    }

    $composeArguments = @()
    if ($temporaryUrl) {
        $timeout = Get-TunnelReadyTimeout
        $previousContainer = Invoke-Compose --profile temp-tunnel ps --status running --quiet tunnel
        if (-not $previousContainer) {
            Clear-TunnelUrl
        }
        $composeArguments += @('--profile', 'temp-tunnel')
    } else {
        Invoke-Compose --profile temp-tunnel stop tunnel
        Clear-TunnelUrl
    }

    $composeArguments += @('up', '-d')
    if ($buildImage) {
        $composeArguments += '--build'
    }
    Invoke-Compose @composeArguments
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
$buildImage = $false
$followLogs = $false
$service = $null
$overrides = @{}
try {
    for ($index = 1; $index -lt $args.Count; $index++) {
        $argument = $args[$index]
        switch -Regex ("$command/$argument") {
            '^(start|restart)/(-UseTemporaryUrl|--use-temporary-url)$' { $temporaryUrl = $true }
            '^start/(-Build|--build)$' { $buildImage = $true }
            '^start/(-ConfigUrl|--config-url|-Branch|--branch)$' {
                $index++
                if ($index -ge $args.Count -or -not $args[$index] -or $args[$index] -like '-*') {
                    throw "$argument requires a value."
                }
                if ($argument -in @('-ConfigUrl', '--config-url')) {
                    $overrides['CONFIG_URL'] = $args[$index]
                } else {
                    $overrides['GIT_BRANCH'] = $args[$index]
                }
            }
            '^logs/(-Follow|--follow|-f)$' { $followLogs = $true }
            '^logs/(npps4|admin-api|web-watcher|caddy|watcher|tunnel)$' {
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
        'restart' {
            Assert-EnvFile
            Stop-Stack
            Start-Stack
        }
        'status' {
            Invoke-Compose --profile temp-tunnel ps -a
            if (Test-Path -LiteralPath 'runtime/git-revision.txt' -PathType Leaf) {
                "Git revision: $((Get-Content -LiteralPath 'runtime/git-revision.txt' -Raw).Trim())"
            }
            if (Test-Path -LiteralPath 'runtime/config-updated.txt' -PathType Leaf) {
                "Config updated: $((Get-Content -LiteralPath 'runtime/config-updated.txt' -Raw).Trim())"
            }
            if (Test-Path -LiteralPath 'runtime/preflight-status.json' -PathType Leaf) {
                try {
                    $preflight = Get-Content -LiteralPath 'runtime/preflight-status.json' -Raw | ConvertFrom-Json
                    $checkedAt = $preflight.checked_at
                    if ($checkedAt -is [DateTime]) {
                        $checkedAt = $checkedAt.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ', [Globalization.CultureInfo]::InvariantCulture)
                    }
                    switch ($preflight.status) {
                        'failed' {
                            "Preflight check: FAILED ($($preflight.reason), revision $($preflight.revision), checked $checkedAt)"
                        }
                        { $_ -in @('passed', 'skipped') } {
                            "Preflight check: $($preflight.status) ($checkedAt)"
                        }
                    }
                } catch {
                    'Preflight check: status unavailable'
                }
            }
            if (Test-Path -LiteralPath 'runtime/web-git-revision.txt' -PathType Leaf) {
                "Web Git revision: $((Get-Content -LiteralPath 'runtime/web-git-revision.txt' -Raw).Trim())"
            }
            if (Test-Path -LiteralPath 'runtime/web-build-status.json' -PathType Leaf) {
                try {
                    $webBuild = Get-Content -LiteralPath 'runtime/web-build-status.json' -Raw | ConvertFrom-Json
                    $checkedAt = $webBuild.checked_at
                    if ($checkedAt -is [DateTime]) {
                        $checkedAt = $checkedAt.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ', [Globalization.CultureInfo]::InvariantCulture)
                    }
                    if ($webBuild.status) {
                        $detail = $webBuild.reason
                        if ($webBuild.revision) {
                            $detail += ", revision $($webBuild.revision)"
                        }
                        "Web build: $($webBuild.status.ToUpperInvariant()) ($detail, checked $checkedAt)"
                    }
                } catch {
                    'Web build: status unavailable'
                }
            }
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
