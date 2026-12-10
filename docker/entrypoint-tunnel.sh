#!/usr/bin/env bash
set -euo pipefail
umask 022

runtime=/runtime
url_file=$runtime/tunnel-url.txt
state_file=$runtime/tunnel-state.json
target="http://caddy:${CADDY_TUNNEL_PORT:-8081}"
protocol=${CLOUDFLARED_PROTOCOL:-auto}
url_pattern='https://[a-z0-9-]+\.trycloudflare\.com'
started_at=$(date -u +'%Y-%m-%dT%H:%M:%SZ')
scratch=$(mktemp -d)
cloudflared_pid=
probe_pid=
public_url=
published_url=
next_probe=0

atomic_write() {
    local destination=$1
    printf '%s\n' "$2" > "$destination.tmp" && mv -f -- "$destination.tmp" "$destination"
}

write_state() {
    local status=$1 url=${2:-}
    local state
    state=$(jq -n --arg status "$status" --arg url "$url" --arg target "$target" \
        --arg started_at "$started_at" --arg container_id "$HOSTNAME" '
        {
            $status,
            url: (if $url == "" then null else $url end),
            admin_url: (if $url == "" then null else $url + "/admin/" end),
            server_info_url: (if $url == "" then null else $url + "/server_info.json" end),
            $target, $started_at, $container_id
        }
    ') || return 1
    atomic_write "$state_file" "$state"
}

# ShellCheck cannot follow the EXIT trap to this function.
# shellcheck disable=SC2317,SC2329
cleanup() {
    rm -f -- "$url_file" "$url_file.tmp" || :
    write_state stopped "$published_url" || :
    if [[ -n $probe_pid ]]; then
        kill -TERM "$probe_pid" 2>/dev/null || :
        wait "$probe_pid" 2>/dev/null || :
    fi
    if [[ -n $cloudflared_pid ]]; then
        kill -TERM "$cloudflared_pid" 2>/dev/null || :
        wait "$cloudflared_pid" 2>/dev/null || :
    fi
    rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 0' TERM INT

rm -f -- "$url_file"
write_state starting

options=(tunnel --no-autoupdate --url "$target")
case $protocol in
    auto) ;;
    http2|quic) options+=(--protocol "$protocol") ;;
    *)
        printf '[tunnel] CLOUDFLARED_PROTOCOL must be auto, http2, or quic.\n' >&2
        exit 1
        ;;
esac

start_probe() {
    curl -q --silent --connect-timeout 3 --max-time 5 --proto '=https' \
        --output "$scratch/response.json" --write-out '%{http_code}' \
        "$public_url/server_info.json" > "$scratch/status" 2>/dev/null &
    probe_pid=$!
}

valid_server_info() {
    [[ $(<"$scratch/status") == 200 ]] &&
        jq -eRs '
            # jq accepts non-JSON tokens such as NaN. Check unquoted tokens
            # before parsing exactly one JSON object.
            (gsub("\"([^\"\\\\]|\\\\.)*\""; "\"\"") |
                [scan("[A-Za-z0-9.+-]+")] | all(test(
                    "^(true|false|null|-?(0|[1-9][0-9]*)(\\.[0-9]+)?([eE][+-]?[0-9]+)?)\\z"
                ))) and (fromjson | type == "object")
        ' "$scratch/response.json" >/dev/null 2>&1
}

check_probe() {
    if [[ -n $probe_pid ]] && ! kill -0 "$probe_pid" 2>/dev/null; then
        if wait "$probe_pid" && valid_server_info; then
            atomic_write "$url_file" "$public_url"
            write_state ready "$public_url"
            published_url=$public_url
            printf '[tunnel] Public URL ready at %s\n' "$public_url"
        fi
        probe_pid=
        next_probe=$(( SECONDS + 2 ))
    fi
    if [[ -z $published_url && -n $public_url && -z $probe_pid ]] &&
       (( SECONDS >= next_probe )); then
        start_probe
    fi
}

mkfifo "$scratch/cloudflared.log"
cloudflared "${options[@]}" > "$scratch/cloudflared.log" 2>&1 &
cloudflared_pid=$!
exec {log_fd}< "$scratch/cloudflared.log"

partial_line=
while :; do
    if IFS= read -r -t 1 -u "$log_fd" line; then
        line=$partial_line$line
        partial_line=
        printf '%s\n' "$line"
        if [[ -z $public_url && $line =~ $url_pattern ]]; then
            public_url=${BASH_REMATCH[0]}
        fi
    else
        read_status=$?
        partial_line+=$line
        if (( read_status <= 128 )); then
            if [[ -n $partial_line ]]; then
                printf '%s\n' "$partial_line"
            fi
            break
        fi
    fi
    if kill -0 "$cloudflared_pid" 2>/dev/null; then
        check_probe
    fi
done

exit_status=0
wait "$cloudflared_pid" || exit_status=$?
cloudflared_pid=
exit "$exit_status"
