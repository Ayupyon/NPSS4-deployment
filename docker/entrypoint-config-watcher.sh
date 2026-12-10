#!/usr/bin/env bash
set -euo pipefail
umask 022

validate_config() {
    [[ -f $1 ]] || return 1
    # ConfigData reads NPPS4_CONFIG at import time. Suppress diagnostics that can
    # contain values from the TOML, the environment, or the key file.
    NPPS4_CONFIG="$1" /opt/venv/bin/python - >/dev/null 2>&1 <<'PYTHON'
import os
from pathlib import Path

from Cryptodome.PublicKey import RSA
from npps4.config.data import ConfigData

config = ConfigData.model_validate({})
password = os.environ.get("NPPS_KEY_PASSWORD", config.main.server_private_key_password)
RSA.import_key(Path(config.main.server_private_key).read_bytes(), password or None)
PYTHON
}

cd /app
if [[ ${1:-} == --validate ]]; then
    validate_config "$2"
    exit
fi

config=/config/config.toml
runtime=/runtime
ready_file=/tmp/npps4-config-watcher-ready
interval=${CONFIG_POLL_INTERVAL:-60}
auth_header=${CONFIG_AUTH_HEADER:-}

if [[ ! $interval =~ ^[1-9][0-9]{0,8}$ || -z ${CONFIG_URL:-} ||
      $auth_header == *[$'\r\n']* ]]; then
    printf '[config-watcher] Set CONFIG_URL, a positive CONFIG_POLL_INTERVAL, and at most one CONFIG_AUTH_HEADER.\n' >&2
    exit 1
fi

candidate=$(mktemp /config/.config-watcher.XXXXXX)
headers=$(mktemp)
trap 'rm -f -- "$candidate" "$headers" "$ready_file"' EXIT
trap 'exit 0' TERM INT
rm -f -- "$ready_file"
exec 9>>"$runtime/.config-watcher.lock"

stamp() {
    date -u +'%Y-%m-%dT%H:%M:%SZ'
}

atomic_write() {
    local destination=$1
    printf '%s\n' "$2" > "$destination.tmp" && mv -f -- "$destination.tmp" "$destination"
}

write_status() {
    local status=$1 reason=$2
    printf '{\n  "status": "%s",\n  "reason": "%s",\n  "checked_at": "%s"\n}\n' \
        "$status" "$reason" "$(stamp)" > "$runtime/config-status.json.tmp"
    mv -f -- "$runtime/config-status.json.tmp" "$runtime/config-status.json"
    if [[ $status == retrying ]]; then
        printf '[config-watcher] %s\n' "$reason" >&2
    fi
}

response_header() {
    awk -v name="$1" '
        /^HTTP\// { value = "" }
        index(tolower($0), name ":") == 1 {
            value = substr($0, length(name) + 2)
            sub(/^[ \t]+/, "", value)
            sub(/[ \t\r]+$/, "", value)
        }
        END { print value }
    ' "$headers"
}

fetch_config() {
    local -a options=() request_headers=()
    if [[ -n $auth_header ]]; then
        request_headers+=("$auth_header")
    else
        options+=(--location --max-redirs 5)
    fi
    if [[ -f $ready_file && -f $config ]]; then
        [[ -z $etag ]] || request_headers+=("If-None-Match: $etag")
        [[ -z $last_modified ]] || request_headers+=("If-Modified-Since: $last_modified")
    fi

    printf '%s\n' "${request_headers[@]}" |
        curl -q --silent --proto '=http,https' --connect-timeout 10 --max-time 30 \
            "${options[@]}" --header @- --dump-header "$headers" --output "$candidate" \
            --write-out '%{http_code}' --url "$CONFIG_URL" 2>/dev/null
}

signal_config_change() {
    local checksum next_token current_checksum= asset_revision=
    checksum=$(sha256sum < "$config") || return 1
    next_token=${checksum%% *}
    if [[ -f $runtime/restart.token ]]; then
        {
            IFS= read -r current_checksum || :
            IFS= read -r asset_revision || :
        } < "$runtime/restart.token" || return 1
    fi
    if [[ $next_token != "$current_checksum" ]]; then
        if [[ $asset_revision == assets-revision=* ]]; then
            next_token+=$'\n'$asset_revision
        fi
        atomic_write "$runtime/config-updated.txt" "$(stamp)" &&
            atomic_write "$runtime/restart.token" "$next_token"
    fi
}

poll_config() {
    local http_status result=unchanged
    if ! http_status=$(fetch_config); then
        write_status retrying 'Config download failed'
        return
    fi
    case $http_status in
        304)
            if [[ -f $ready_file && -f $config ]]; then
                write_status unchanged 'Config is current'
            else
                write_status retrying 'Config endpoint returned 304 without an active config'
            fi
            return
            ;;
        200) ;;
        *)
            write_status retrying "Config download returned HTTP $http_status"
            return
            ;;
    esac

    if [[ ! -f $ready_file ]] || ! cmp -s -- "$candidate" "$config"; then
        if ! validate_config "$candidate"; then
            write_status retrying 'Config or server key failed validation'
            return
        fi
        if ! cmp -s -- "$candidate" "$config"; then
            local next_candidate
            next_candidate=$(mktemp /config/.config-watcher.XXXXXX)
            if ! mv -f -- "$candidate" "$config"; then
                rm -f -- "$next_candidate"
                write_status retrying 'Could not install the validated config'
                return
            fi
            candidate=$next_candidate
            result=updated
        fi
    fi

    if ! signal_config_change; then
        write_status retrying 'Could not record the config reload'
        return
    fi
    touch "$ready_file"
    etag=$(response_header etag)
    last_modified=$(response_header last-modified)
    if [[ $result == updated ]]; then
        printf '[config-watcher] Installed validated config.\n'
        write_status updated 'Installed validated config'
    else
        write_status unchanged 'Config is current'
    fi
}

etag=
last_modified=
if validate_config "$config"; then
    touch "$ready_file"
fi
while :; do
    # The updater holds this lock from compatibility validation through recreation.
    if flock -n 9; then
        poll_config
        flock -u 9
    fi
    sleep "$interval" &
    wait "$!"
done
