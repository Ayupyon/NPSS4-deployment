#!/usr/bin/env bash
set -euo pipefail

if [[ -z ${NPPS_KEY_PASSWORD:-} ]]; then
    unset NPPS_KEY_PASSWORD
fi

graceful_timeout=${GRACEFUL_STOP_TIMEOUT:-15}
admin_port=${ADMIN_API_PORT-51377}
trusted_forwarders=127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16
token_file=/runtime/restart.token
server_pid=
shutdown_signal=

if [[ ! $graceful_timeout =~ ^(0|[1-9][0-9]{0,8})$ ]]; then
    printf '[admin-api] GRACEFUL_STOP_TIMEOUT must be a nonnegative whole number.\n' >&2
    exit 1
fi
if [[ ! $admin_port =~ ^[1-9][0-9]{0,4}$ ]] || (( admin_port > 65535 )); then
    printf '[admin-api] ADMIN_API_PORT must be an integer from 1 to 65535.\n' >&2
    exit 1
fi

trap 'shutdown_signal=TERM' TERM
trap 'shutdown_signal=INT' INT

read_token() {
    head -n 1 "$token_file" 2>/dev/null || :
}

pause() {
    sleep "$1" &
    wait "$!" || :
}

stop_server() {
    local signal=$1 deadline=$(( SECONDS + graceful_timeout ))

    # Stop the entire API process group before restarting.
    kill -s "$signal" -- "-$server_pid" 2>/dev/null ||
        kill -s "$signal" "$server_pid" 2>/dev/null || :
    while kill -0 -- "-$server_pid" 2>/dev/null || kill -0 "$server_pid" 2>/dev/null; do
        if (( SECONDS >= deadline )); then
            printf '[admin-api] Graceful shutdown timed out.\n' >&2
            kill -KILL -- "-$server_pid" 2>/dev/null || kill -KILL "$server_pid" 2>/dev/null || :
            break
        fi
        pause 0.2
    done
    wait "$server_pid" || :
}

cd /app
while [[ -z $shutdown_signal ]]; do
    token=$(read_token)
    env --default-signal=INT setsid /opt/venv/bin/python -m uvicorn npps4.run.admin_api:main \
        --host 0.0.0.0 --port "$admin_port" --proxy-headers --forwarded-allow-ips="$trusted_forwarders" &
    server_pid=$!

    while [[ -z $shutdown_signal ]] && kill -0 "$server_pid" 2>/dev/null; do
        if [[ $(read_token) != "$token" ]]; then
            break
        fi
        pause 2
    done

    if [[ -n $shutdown_signal ]]; then
        stop_server "$shutdown_signal"
    elif [[ $(read_token) != "$token" ]]; then
        printf '[admin-api] Reloading after a deployment update.\n'
        stop_server TERM
    else
        printf '[admin-api] Admin API exited. Docker will restart the container.\n' >&2
        stop_server TERM
        pause 3
        if [[ -n $shutdown_signal ]]; then
            exit 0
        fi
        exit 1
    fi
done
