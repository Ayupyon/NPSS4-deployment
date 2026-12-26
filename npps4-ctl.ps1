#!/usr/bin/env pwsh
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

function Show-Usage {
    @'
Usage: npps4-ctl.ps1 start [-UseTemporaryUrl|--use-temporary-url]
       npps4-ctl.ps1 stop
       npps4-ctl.ps1 restart [-UseTemporaryUrl|--use-temporary-url]
       npps4-ctl.ps1 reload
       npps4-ctl.ps1 status
       npps4-ctl.ps1 url
       npps4-ctl.ps1 logs [npps4|admin-api|assets-init|caddy|tunnel] [-Follow|-f|--follow]

Start and restart pull missing images and initialize releases before starting consumers.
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
        throw 'Create .env from .env.example and select compatible versions and release inputs.'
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

function Invoke-Preflight([string]$ValidationMode = '--validate-only') {
    Assert-EnvFile
    Invoke-ActiveCompose config --quiet
    foreach ($directory in 'data', 'keys', 'config', 'runtime') {
        [void][IO.Directory]::CreateDirectory((Join-Path $PSScriptRoot $directory))
    }
    Invoke-ActiveCompose run --rm --no-deps --pull never -T assets-init $ValidationMode
}

function Start-Stack {
    Assert-EnvFile
    $previousContainer = ''
    if ($temporaryUrl) {
        $timeout = Get-TunnelReadyTimeout
        $previousContainer = Invoke-Compose --profile temp-tunnel ps --status running --quiet tunnel
    }
    Invoke-ActiveCompose pull --policy missing assets-init
    Invoke-Preflight
    Invoke-ActiveCompose pull --policy missing caddy
    if ($temporaryUrl) {
        & docker image inspect npps4-tunnel:local *> $null
        if ($LASTEXITCODE -ne 0) {
            Invoke-Compose --profile temp-tunnel build tunnel
        }
    }

    # Each release tree activates separately. Stop consumers before initialization.
    Invoke-Compose --profile temp-tunnel stop caddy admin-api npps4
    try {
        Invoke-ActiveCompose run --rm --no-deps --pull never -T assets-init
    } catch {
        throw 'Release initialization failed; consumers remain stopped. Select a compatible pair and retry.'
    }
    try {
        Invoke-ActiveCompose up -d --no-deps --no-build --pull never --wait --wait-timeout 180 npps4
        Invoke-ActiveCompose up -d --no-deps --force-recreate --no-build --pull never --wait --wait-timeout 180 admin-api
        Invoke-ActiveCompose up -d --no-deps --no-build --pull never --wait --wait-timeout 180 caddy
    } catch {
        try {
            Invoke-Compose --profile temp-tunnel stop caddy admin-api npps4
        } catch { }
        throw 'A service did not become ready; consumers were stopped. Inspect their logs before retrying.'
    }
    if ($temporaryUrl) {
        if (-not $previousContainer) {
            Clear-TunnelUrl
        }
        Invoke-Compose --profile temp-tunnel up -d --no-deps --no-build --pull never tunnel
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

function Invoke-Reload {
    Invoke-Preflight '--validate-config-only'
    Invoke-ActiveCompose run --rm --no-deps --pull never -T assets-init --reload
    '[npps4-ctl] Local configuration reload requested.'
}

$command = $args[0]
if ($command -in @('-h', '--help', 'help')) {
    Show-Usage
    exit 0
}
if ($command -cnotin @('start', 'stop', 'restart', 'reload', 'status', 'url', 'logs')) {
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
            '^logs/(-Follow|--follow|-f)$' { $followLogs = $true }
            '^logs/(npps4|admin-api|assets-init|caddy|tunnel)$' {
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
        'restart' { Start-Stack }
        'reload' { Invoke-Reload }
        'status' {
            Invoke-Compose --profile temp-tunnel ps -a
            Show-StatusFile 'Apply status' 'runtime/compiled/apply-status.json'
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
