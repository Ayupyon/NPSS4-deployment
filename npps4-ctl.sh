#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
url_file=runtime/tunnel-url.txt
state_file=runtime/tunnel-state.json

usage() {
    cat <<'USAGE'
Usage: npps4-ctl.sh [--no-sudo] <command> [options]

  start [--use-temporary-url]
  stop
  restart [--use-temporary-url]
  reload
  status
  url
  logs [npps4|admin-api|assets-init|caddy|tunnel] [-f|--follow]

Docker commands use sudo by default. Pass --no-sudo before or after the command to disable it.
Start and restart pull missing images and initialize releases before starting consumers.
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
    else
        sudo --preserve-env=SERVER_IMAGE,BASE_ASSETS_TAG,WEB_TAG,BASE_ASSETS_REPO,WEB_REPO,STATIC_ASSETS_DIR,ALLOW_ONLINE_INSTALL,GITHUB_TOKEN,NPPS_KEY_PASSWORD,CADDY_BIND_HOST,CADDY_HOST_PORT,NPPS4_WORKER,HTTP_PROXY,HTTPS_PROXY,ALL_PROXY,NO_PROXY docker "$@"
    fi
}

compose() {
    docker_cli compose "$@"
}

active_compose() {
    if [[ $temporary_url == true ]]; then
        compose --profile temp-tunnel "$@"
    else
        compose "$@"
    fi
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
    [[ -f .env ]] || die 'Create .env from .env.example and select compatible versions and release inputs.'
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

show_status() {
    local label=$1 file=$2
    if [[ -r $file ]]; then
        printf '%s: %s\n' "$label" "$(<"$file")"
    fi
}

stop_stack() {
    compose --profile temp-tunnel stop
    rm -f -- "$url_file"
}

preflight() {
    require_env
    active_compose config --quiet
    mkdir -p data keys config runtime
    active_compose run --rm --no-deps --pull never -T assets-init "${1:---validate-only}"
}

reload_config() {
    preflight --validate-config-only
    active_compose run --rm --no-deps --pull never -T assets-init --reload
    printf '[npps4-ctl] Local configuration reload requested.\n'
}

start_stack() {
    local timeout previous_container='' current_container expected_container=''
    require_env
    if [[ $temporary_url == true ]]; then
        timeout=$(tunnel_ready_timeout) || return 1
        previous_container=$(compose --profile temp-tunnel ps --status running --quiet tunnel) || return 1
    fi
    active_compose pull --policy missing assets-init
    preflight
    active_compose pull --policy missing caddy
    if [[ $temporary_url == true ]] && ! docker_cli image inspect npps4-tunnel:local >/dev/null 2>&1; then
        compose --profile temp-tunnel build tunnel
    fi

    # Both trees activate separately. Stop every consumer before either changes.
    # Keep a running tunnel and its public URL intact through the cutover.
    compose --profile temp-tunnel stop caddy admin-api npps4
    if ! active_compose run --rm --no-deps --pull never -T assets-init; then
        die 'Release initialization failed; consumers remain stopped. Select a compatible pair and retry.'
    fi
    if ! active_compose up -d --no-deps --no-build --pull never --wait --wait-timeout 180 npps4 ||
       ! active_compose up -d --no-deps --force-recreate --no-build --pull never --wait --wait-timeout 180 admin-api ||
       ! active_compose up -d --no-deps --no-build --pull never --wait --wait-timeout 180 caddy; then
        compose --profile temp-tunnel stop caddy admin-api npps4 || :
        die 'A service did not become ready; consumers were stopped. Inspect their logs before retrying.'
    fi
    if [[ $temporary_url == true ]]; then
        if [[ -z $previous_container ]]; then
            rm -f -- "$url_file"
        fi
        compose --profile temp-tunnel up -d --no-deps --no-build --pull never tunnel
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
    start|stop|restart|reload|status|url|logs) shift ;;
    *) usage_error 'Specify a valid command.' ;;
esac

temporary_url=false
follow=false
service=
while (( $# > 0 )); do
    case "$command:$1" in
        *:--no-sudo) use_sudo=false ;;
        start:--use-temporary-url|restart:--use-temporary-url) temporary_url=true ;;
        logs:-f|logs:--follow) follow=true ;;
        logs:npps4|logs:admin-api|logs:assets-init|logs:caddy|logs:tunnel)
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
    restart) start_stack ;;
    reload) reload_config ;;
    status)
        compose --profile temp-tunnel ps -a
        show_status 'Apply status' runtime/compiled/apply-status.json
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
