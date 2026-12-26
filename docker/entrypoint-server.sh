#!/usr/bin/env bash
set -euo pipefail

if [[ -z ${NPPS_KEY_PASSWORD:-} ]]; then
    unset NPPS_KEY_PASSWORD
fi

graceful_timeout=${GRACEFUL_STOP_TIMEOUT:-15}
trusted_forwarders=127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16
token_file=/runtime/restart.token
server_pid=
health_pid=
shutdown_signal=

if [[ ! $graceful_timeout =~ ^(0|[1-9][0-9]{0,8})$ ]]; then
    printf '[npps4] GRACEFUL_STOP_TIMEOUT must be a nonnegative whole number.\n' >&2
    exit 1
fi

trap 'shutdown_signal=TERM' TERM
trap 'shutdown_signal=INT' INT

read_token() {
    cat "$token_file" 2>/dev/null || :
}

pause() {
    sleep "$1" &
    wait "$!" || :
}

stop_server() {
    local signal=$1 deadline=$(( SECONDS + graceful_timeout ))

    # Withdraw readiness before stopping the process group.
    kill "$health_pid" 2>/dev/null || :
    wait "$health_pid" 2>/dev/null || :

    # Include migrations, fix scripts, and worker processes in shutdown.
    kill -s "$signal" -- "-$server_pid" 2>/dev/null ||
        kill -s "$signal" "$server_pid" 2>/dev/null || :
    while kill -0 -- "-$server_pid" 2>/dev/null || kill -0 "$server_pid" 2>/dev/null; do
        if (( SECONDS >= deadline )); then
            printf '[npps4] Graceful shutdown timed out.\n' >&2
            kill -KILL -- "-$server_pid" 2>/dev/null || kill -KILL "$server_pid" 2>/dev/null || :
            break
        fi
        pause 0.2
    done
    wait "$server_pid" || :
}

# The initializer takes the exclusive form of this lock before installing.
# Holding it for the whole container lifetime prevents live cache replacement.
exec 9</runtime/deployment.lock
if ! flock -s -n 9; then
    printf '[npps4] Release cache is being initialized.\n' >&2
    exit 1
fi
if [[ -e /runtime/release-in-progress ]]; then
    printf '[npps4] Release initialization is incomplete.\n' >&2
    exit 1
fi

cd /app
while [[ -z $shutdown_signal ]]; do
    token=$(read_token)
    if [[ -z $token ]]; then
        printf '[npps4] Restart token is missing. Run assets-init first.\n' >&2
        exit 1
    fi
    env --default-signal=INT FORWARDED_ALLOW_IPS="$trusted_forwarders" setsid /opt/venv/bin/python /app/main.py \
        -H 0.0.0.0 -p 51376 -w "${NPPS4_WORKER:-1}" &
    server_pid=$!
    NPPS4_START_TOKEN="$token" /opt/venv/bin/python /usr/local/bin/health-gate.py &
    health_pid=$!

    while [[ -z $shutdown_signal ]] && kill -0 "$server_pid" 2>/dev/null; do
        if [[ $(read_token) != "$token" ]]; then
            break
        fi
        pause 2
    done

    if [[ -n $shutdown_signal ]]; then
        stop_server "$shutdown_signal"
    elif [[ $(read_token) != "$token" ]]; then
        printf '[npps4] Reloading after a deployment update.\n'
        stop_server TERM
    else
        printf '[npps4] Server exited. Docker will restart the container.\n' >&2
        stop_server TERM
        pause 3
        if [[ -n $shutdown_signal ]]; then
            exit 0
        fi
        exit 1
    fi
done
