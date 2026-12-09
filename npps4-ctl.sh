#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
url_file=runtime/tunnel-url.txt
state_file=runtime/tunnel-state.json

usage() {
    cat <<'USAGE'
Usage: npps4-ctl.sh [--no-sudo] <command> [options]

  start [--use-temporary-url] [--config-url URL] [--branch BRANCH] [--build]
  stop
  restart [--use-temporary-url]
  status
  url
  logs [npps4|admin-api|web-watcher|caddy|watcher|tunnel] [-f|--follow]

Docker commands use sudo by default. Pass --no-sudo before or after the command to disable it.
USAGE
}

die() {
    printf '%s\n' "$*" >&2
    exit 1
}

usage_error() {
    printf '%s\n' "$*" >&2
    usage >&2
    exit 2
}

docker_cli() {
    if [[ $use_sudo == false ]]; then
        docker "$@"
    elif [[ -n ${CONFIG_URL+x} || -n ${GIT_BRANCH+x} ]]; then
        sudo --preserve-env=CONFIG_URL,GIT_BRANCH docker "$@"
    else
        sudo docker "$@"
    fi
}

compose() {
    docker_cli compose "$@"
}

require_compose() {
    if [[ $use_sudo == true ]] && ! command -v sudo >/dev/null 2>&1; then
        die 'sudo is required by default. Use --no-sudo to run Docker directly.'
    fi
    if ! command -v docker >/dev/null 2>&1 || ! compose version >/dev/null; then
        die 'Docker with the Docker Compose plugin is required.'
    fi
}

require_env() {
    [[ -f .env ]] || die 'Create .env from .env.example and set GIT_REPO_URL, CONFIG_URL, and WEB_GIT_REPO_URL.'
}

read_url() {
    local expected_container=${1:-} state url
    [[ -f $url_file && -f $state_file ]] || return 1
    IFS= read -r url < "$url_file" || return 1
    [[ $url =~ ^https://[a-z0-9-]+\.trycloudflare\.com$ ]] || return 1
    state=$(cat "$state_file" 2>/dev/null) || return 1
    grep -Eq '^[[:space:]]*"status":[[:space:]]*"ready",' <<< "$state" &&
        grep -Fq "\"url\": \"$url\"" <<< "$state" || return 1
    if [[ -n $expected_container ]]; then
        if grep -Eq '^[[:space:]]*"container_id":' <<< "$state"; then
            grep -Fq "\"container_id\": \"${expected_container:0:12}\"" <<< "$state" || return 1
        else
            # Older images announce readiness in their own container log.
            docker_cli logs "$expected_container" 2>/dev/null |
                grep -Fx "[tunnel] Public URL ready at $url" >/dev/null || return 1
        fi
    fi
    printf '%s\n' "$url"
}

tunnel_ready_timeout() {
    local timeout
    timeout=$(compose --profile temp-tunnel config --environment |
        awk '/^TUNNEL_READY_TIMEOUT=/ && !found++ { sub(/^[^=]+=/, ""); print }') || return 1
    timeout=${timeout:-45}
    [[ $timeout =~ ^(0|[1-9][0-9]{0,8})$ ]] ||
        die 'TUNNEL_READY_TIMEOUT must be a nonnegative whole number.'
    printf '%s\n' "$timeout"
}

wait_for_tunnel() {
    local timeout=$1 expected_container=$2 url exited
    local deadline=$(( SECONDS + timeout ))
    while :; do
        if url=$(read_url "$expected_container"); then
            printf 'Temporary public URL: %s\nClient configuration URL: %s/server_info.json\nAdmin URL: %s/admin/\nSaved to: ./%s\n' \
                "$url" "$url" "$url" "$url_file"
            return 0
        fi
        exited=$(compose --profile temp-tunnel ps --status exited --services tunnel) || return 1
        [[ $exited != tunnel ]] || die 'The tunnel exited. Run npps4-ctl.sh logs tunnel.'
        (( SECONDS < deadline )) || die "The tunnel was not ready after $timeout seconds. Run npps4-ctl.sh logs tunnel."
        sleep 1
    done
}

stop_stack() {
    compose --profile temp-tunnel stop
    rm -f -- "$url_file"
}

start_stack() {
    local timeout previous_container current_container expected_container=''
    local -a compose_arguments=(up -d)
    require_env
    mkdir -p data keys config runtime

    if [[ $build == true ]]; then
        compose_arguments+=(--build)
    fi
    if [[ $temporary_url == true ]]; then
        timeout=$(tunnel_ready_timeout) || return 1
        previous_container=$(compose --profile temp-tunnel ps --status running --quiet tunnel) || return 1
        if [[ -z $previous_container ]]; then
            rm -f -- "$url_file"
        fi
        compose_arguments=(--profile temp-tunnel "${compose_arguments[@]}")
    else
        compose --profile temp-tunnel stop tunnel
        rm -f -- "$url_file"
    fi

    compose "${compose_arguments[@]}"
    if [[ $temporary_url == true ]]; then
        current_container=$(compose --profile temp-tunnel ps --all --quiet tunnel) || return 1
        [[ -n $current_container ]] || die 'The tunnel container is missing. Run npps4-ctl.sh logs tunnel.'
        if [[ -n $previous_container && $current_container != "$previous_container" ]]; then
            expected_container=$current_container
        fi
        wait_for_tunnel "$timeout" "$expected_container"
    fi
}

use_sudo=true
while [[ ${1:-} == --no-sudo ]]; do
    use_sudo=false
    shift
done

command=${1:-}
case $command in
    -h|--help|help) usage; exit 0 ;;
    start|stop|restart|status|url|logs) shift ;;
    *) usage_error 'Specify a valid command.' ;;
esac

temporary_url=false
build=false
follow=false
service=
while (( $# > 0 )); do
    case "$command:$1" in
        *:--no-sudo) use_sudo=false ;;
        start:--use-temporary-url|restart:--use-temporary-url) temporary_url=true ;;
        start:--build) build=true ;;
        start:--config-url|start:--branch)
            [[ $# -ge 2 && -n $2 && $2 != -* ]] || usage_error "$1 requires a value."
            if [[ $1 == --config-url ]]; then
                export CONFIG_URL="$2"
            else
                export GIT_BRANCH="$2"
            fi
            shift
            ;;
        logs:-f|logs:--follow) follow=true ;;
        logs:npps4|logs:admin-api|logs:web-watcher|logs:caddy|logs:watcher|logs:tunnel)
            [[ -z $service ]] || usage_error 'Specify at most one service for logs.'
            service=$1
            ;;
        *) usage_error "Unexpected argument for '$command'. See --help." ;;
    esac
    shift
done

if [[ $command == url ]]; then
    read_url || die 'A temporary tunnel URL is not ready.'
    exit 0
fi

require_compose
case $command in
    start) start_stack ;;
    stop) stop_stack ;;
    restart)
        require_env
        stop_stack
        start_stack
        ;;
    status)
        compose --profile temp-tunnel ps -a
        if [[ -f runtime/git-revision.txt ]]; then
            printf 'Git revision: %s\n' "$(<runtime/git-revision.txt)"
        fi
        if [[ -f runtime/config-updated.txt ]]; then
            printf 'Config updated: %s\n' "$(<runtime/config-updated.txt)"
        fi
        if [[ -f runtime/preflight-status.json ]]; then
            awk -F '"' '
                $2 == "status" { status = $4 }
                $2 == "checked_at" { checked_at = $4 }
                $2 == "revision" { revision = $4 }
                $2 == "reason" { reason = $4 }
                END {
                    if (status == "failed")
                        printf "Preflight check: FAILED (%s, revision %s, checked %s)\n", reason, revision, checked_at
                    else if (status == "passed" || status == "skipped")
                        printf "Preflight check: %s (%s)\n", status, checked_at
                }
            ' runtime/preflight-status.json
        fi
        if [[ -f runtime/web-git-revision.txt ]]; then
            printf 'Web Git revision: %s\n' "$(<runtime/web-git-revision.txt)"
        fi
        if [[ -f runtime/web-build-status.json ]]; then
            awk -F '"' '
                $2 == "status" { status = $4 }
                $2 == "checked_at" { checked_at = $4 }
                $2 == "revision" { revision = $4 }
                $2 == "reason" { reason = $4 }
                END {
                    if (status != "") {
                        printf "Web build: %s (%s", toupper(status), reason
                        if (revision != "")
                            printf ", revision %s", revision
                        printf ", checked %s)\n", checked_at
                    }
                }
            ' runtime/web-build-status.json
        fi
        if url=$(read_url); then
            printf 'Temporary public URL: %s\nAdmin URL: %s/admin/\n' "$url" "$url"
        fi
        ;;
    logs)
        log_options=(--profile temp-tunnel logs)
        if [[ $follow == true ]]; then
            log_options+=(--follow)
        fi
        if [[ -n $service ]]; then
            log_options+=("$service")
        fi
        compose "${log_options[@]}"
        ;;
esac
