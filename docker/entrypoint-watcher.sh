#!/usr/bin/env bash
set -euo pipefail
umask 022

app=/app
venv=/opt/venv
config=/config/config.toml
candidate=/config/config.toml.tmp
runtime=/runtime
live_data=/live-data
ready_file=/tmp/npps4-watcher-ready
git_branch=${GIT_BRANCH:-main}
git_interval=${GIT_POLL_INTERVAL:-60}
config_interval=${CONFIG_POLL_INTERVAL:-60}
config_auth_header=${CONFIG_AUTH_HEADER:-}
preflight_enabled=${PREFLIGHT_ENABLED-true}
preflight_timeout=${PREFLIGHT_TIMEOUT-30}

log() {
    printf '[watcher] %s\n' "$*" >&2
}

fail() {
    log "$*"
    exit 1
}

rm -f -- "$ready_file"
[[ -n ${GIT_REPO_URL:-} && -n ${CONFIG_URL:-} ]] || fail 'Set GIT_REPO_URL and CONFIG_URL.'
[[ $git_interval =~ ^[1-9][0-9]{0,8}$ && $config_interval =~ ^[1-9][0-9]{0,8}$ ]] ||
    fail 'Polling intervals must be positive whole seconds.'
[[ $preflight_enabled == true || $preflight_enabled == false ]] || fail 'PREFLIGHT_ENABLED must be true or false.'
[[ $preflight_timeout =~ ^[1-9][0-9]{0,8}$ ]] || fail 'PREFLIGHT_TIMEOUT must be positive whole seconds.'
if [[ $git_branch == -* ]] || ! git check-ref-format "refs/heads/$git_branch"; then
    fail 'GIT_BRANCH must name a valid branch.'
fi
[[ ${GIT_RESET_HARD:-false} == true || ${GIT_RESET_HARD:-false} == false ]] ||
    fail 'GIT_RESET_HARD must be true or false.'
[[ $config_auth_header != *$'\r'* && $config_auth_header != *$'\n'* ]] ||
    fail 'CONFIG_AUTH_HEADER must be a single HTTP request header.'

case $GIT_REPO_URL in
    http://*|https://*)
        authority=${GIT_REPO_URL#*://}
        authority=${authority%%/*}
        [[ $authority != *@* && $GIT_REPO_URL != *[?#]* ]] ||
            fail 'Use a Git URL without embedded credentials, queries, or fragments.'
        ;;
esac
if [[ -n ${GIT_AUTH_TOKEN:-} ]]; then
    [[ $GIT_REPO_URL == https://* && $GIT_REPO_URL != *"$GIT_AUTH_TOKEN"* ]] ||
        fail 'Use an HTTPS Git URL and supply the token only through GIT_AUTH_TOKEN.'
fi

scratch=$(mktemp -d)
stage_dir=
preflight_pid=

stop_preflight() {
    [[ -n $preflight_pid ]] || return 0

    local deadline=$(( SECONDS + 3 ))
    kill -TERM -- "-$preflight_pid" 2>/dev/null || kill -TERM "$preflight_pid" 2>/dev/null || :
    while kill -0 -- "-$preflight_pid" 2>/dev/null || kill -0 "$preflight_pid" 2>/dev/null; do
        if (( SECONDS >= deadline )); then
            kill -KILL -- "-$preflight_pid" 2>/dev/null || kill -KILL "$preflight_pid" 2>/dev/null || :
            break
        fi
        sleep 0.1
    done
    wait "$preflight_pid" 2>/dev/null || :
    preflight_pid=
}

clear_staging() {
    stop_preflight
    if [[ -n $stage_dir ]]; then
        git -C "$app" worktree remove --force "$stage_dir/source" >/dev/null 2>&1 || :
        rm -rf -- "$stage_dir"
        git -C "$app" worktree prune --expire now >/dev/null 2>&1 || :
        stage_dir=
    fi
}

cleanup() {
    clear_staging
    rm -f -- "$ready_file" "$candidate"
    rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 0' TERM INT

export LC_ALL=C GIT_TERMINAL_PROMPT=0 PYTHONDONTWRITEBYTECODE=1
if [[ -n ${GIT_AUTH_TOKEN:-} ]]; then
    export GIT_ASKPASS="$scratch/git-askpass"
    cat > "$GIT_ASKPASS" <<'ASKPASS'
#!/usr/bin/env bash
case $1 in
    Username*) printf '%s\n' x-access-token ;;
    Password*) printf '%s\n' "$GIT_AUTH_TOKEN" ;;
    *) exit 1 ;;
esac
ASKPASS
    chmod 0700 "$GIT_ASKPASS"
fi

stamp() {
    date -u +'%Y-%m-%dT%H:%M:%SZ'
}

atomic_write() {
    local destination=$1
    printf '%s\n' "$2" > "$destination.tmp" && mv -f -- "$destination.tmp" "$destination"
}

digest() {
    local checksum
    checksum=$(sha256sum < "$1") || return 1
    printf '%s\n' "${checksum%% *}"
}

remote_git() {
    timeout --foreground 90s git -c credential.helper= -c http.followRedirects=false "$@" >/dev/null 2>&1
}

refresh_revision() {
    if [[ ! -d $app/.git ]]; then
        local clone_dir="$scratch/clone"
        if ! remote_git clone --no-checkout --branch "$git_branch" -- "$GIT_REPO_URL" "$clone_dir" ||
           ! touch "$clone_dir/.git/npps4-initial-checkout" ||
           ! mv -- "$clone_dir/.git" "$app/.git"; then
            rm -rf -- "$clone_dir"
            log 'Git clone failed. Check the repository URL, branch, and credentials.'
            return 1
        fi
        rmdir -- "$clone_dir" || return 1
    fi

    local local_revision local_branch remote_revision
    local_revision=$(git -C "$app" rev-parse HEAD 2>/dev/null) || return 1
    local_branch=$(git -C "$app" branch --show-current 2>/dev/null) || return 1
    if [[ -z $target_revision ]]; then
        target_revision=$local_revision
        target_branch=${local_branch:-$git_branch}
    fi

    git -C "$app" remote set-url origin "$GIT_REPO_URL" >/dev/null 2>&1 || return 1
    if ! remote_git -C "$app" fetch --quiet origin "refs/heads/$git_branch"; then
        log 'Git fetch failed. Keeping the last available candidate.'
        return 1
    fi
    remote_revision=$(git -C "$app" rev-parse FETCH_HEAD 2>/dev/null) || return 1
    if [[ ! -f $app/.git/npps4-initial-checkout && ${GIT_RESET_HARD:-false} == false ]] &&
       ! git -C "$app" merge-base --is-ancestor "$local_revision" "$remote_revision"; then
        target_revision=$local_revision
        target_branch=${local_branch:-$git_branch}
        log 'Git fast-forward failed. The local checkout is still available.'
        return 1
    fi
    target_revision=$remote_revision
    target_branch=$git_branch
}

apply_source() {
    local revision=$1 branch=$2 local_revision local_branch
    local_revision=$(git -C "$app" rev-parse HEAD) || return 1
    local_branch=$(git -C "$app" branch --show-current) || return 1

    if [[ -f $app/.git/npps4-initial-checkout ]]; then
        git -C "$app" switch --force -C "$branch" "$revision" || return 1
        rm -f -- "$app/.git/npps4-initial-checkout"
    elif [[ $local_branch != "$branch" ]]; then
        git -C "$app" switch -C "$branch" "$revision"
    elif [[ $local_revision != "$revision" ]]; then
        if [[ ${GIT_RESET_HARD:-false} == true ]]; then
            git -C "$app" reset --hard "$revision"
        else
            git -C "$app" merge --ff-only "$revision"
        fi
    fi
}

log_diagnostics() {
    python - "$1" >&2 <<'PYTHON'
import collections
import os
import sys

with open(sys.argv[1], encoding="utf-8", errors="replace") as output:
    text = "".join(collections.deque(output, maxlen=20))
password = os.environ.get("NPPS_KEY_PASSWORD")
sys.stderr.write(text.replace(password, "[redacted]") if password else text)
PYTHON
}

run_with_diagnostics() {
    local output="$scratch/python-output"
    if env -u GIT_AUTH_TOKEN -u GIT_ASKPASS -u CONFIG_AUTH_HEADER -u CONFIG_URL "$@" >"$output" 2>&1; then
        return 0
    fi
    log_diagnostics "$output"
    return 1
}

dependencies_ready() {
    local requirements_hash=$1 installed_hash venv_version
    [[ -x $venv/bin/python && -f $venv/pyvenv.cfg && -f $runtime/requirements.sha256 ]] || return 1
    installed_hash=$(<"$runtime/requirements.sha256")
    venv_version=$(awk -F ' = ' '$1 == "version" { print $2 }' "$venv/pyvenv.cfg") || return 1
    [[ $venv_version == "$python_version" && $installed_hash == "$requirements_hash" ]]
}

install_candidate_wheels() (
    local destination=$1
    shopt -s nullglob
    local -a wheels=("$stage_dir/wheels/"*.whl)
    (( ${#wheels[@]} )) || return 0
    run_with_diagnostics env -u NPPS_KEY_PASSWORD "$destination/bin/python" -m pip install \
        --no-cache-dir --no-index --no-deps --force-reinstall "${wheels[@]}"
)

stage_dependencies() {
    local destination=$1 source=$2
    run_with_diagnostics env -u NPPS_KEY_PASSWORD python -m venv "$destination" &&
        run_with_diagnostics env -u NPPS_KEY_PASSWORD "$destination/bin/python" -m pip wheel \
            --no-cache-dir --wheel-dir "$stage_dir/wheels" -r "$source/requirements.txt" &&
        install_candidate_wheels "$destination"
}

validate_config() {
    local source=$1 interpreter=$2 config_file=$3
    shift 3
    run_with_diagnostics env NPPS4_CONFIG="$config_file" PYTHONPATH="$source" "$@" "$interpreter" - <<'PYTHON'
import os
import sys

from pydantic import ValidationError

try:
    from npps4.config import data

    config = data.ConfigData.model_validate({})
except ValidationError as error:
    for field_error in error.errors(include_input=False, include_context=False, include_url=False):
        location = ".".join(map(str, field_error["loc"])) or "<root>"
        print(f'{location}: {field_error["msg"]}', file=sys.stderr)
    sys.exit(1)

isolated_database = os.environ.get("NPPS4_CONFIG_DATABASE_URL")
if isolated_database and (
    config.database.url != isolated_database or config.main.data_directory != os.environ.get("NPPS4_CONFIG_MAIN_DATADIR")
):
    sys.exit("NPPS4 did not resolve the isolated database and data paths.")
PYTHON
}

prepare_preflight_data() (
    local destination=$1 entry
    mkdir -p -- "$destination" || return 1
    shopt -s nullglob dotglob
    for entry in "$live_data"/*; do
        case ${entry##*/} in
            main.sqlite3*|master-overlays) continue ;;
            db)
                # Downloaders can populate missing DBs and overlays locally.
                if [[ -d $entry ]]; then
                    mkdir -- "$destination/db" && cp -as -- "$entry/." "$destination/db/" || return 1
                    continue
                fi
                ;;
        esac
        ln -s -- "$entry" "$destination/" || return 1
    done
)

valid_server_info() {
    python - "$1" >/dev/null 2>&1 <<'PYTHON'
import json
import sys


def reject_constant(value: str) -> None:
    raise ValueError(value)


with open(sys.argv[1], encoding="utf-8") as response:
    json.load(response, parse_constant=reject_constant)
PYTHON
}

run_preflight() {
    local source=$1 interpreter=$2 config_file=$3
    local preflight_dir="$stage_dir/boot" main_settings port deadline http_status
    preflight_failure='Could not prepare isolated startup'
    prepare_preflight_data "$preflight_dir/data" || return 1
    if [[ ! -e $source/data && ! -L $source/data ]]; then
        ln -s -- "$preflight_dir/data" "$source/data" || return 1
    fi

    # Both aliases are needed when TOML already uses the canonical field name.
    main_settings=$(python -c 'import json, sys; print(json.dumps({"data_directory": sys.argv[1]}))' \
        "$preflight_dir/data") || return 1
    local -a isolated_settings=(
        "NPPS4_CONFIG_DATABASE_URL=sqlite+aiosqlite:///$preflight_dir/preflight.sqlite3"
        "NPPS4_CONFIG_MAIN_DATADIR=$preflight_dir/data"
        "NPPS4_CONFIG_MAIN=$main_settings"
    )
    if ! validate_config "$source" "$interpreter" "$config_file" "${isolated_settings[@]}"; then
        preflight_failure='Isolated config validation failed'
        return 1
    fi

    port=$(python - <<'PYTHON'
import socket

with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    print(listener.getsockname()[1])
PYTHON
    ) || return 1

    (
        cd -- "$source" || exit 1
        exec setsid env -u GIT_AUTH_TOKEN -u GIT_ASKPASS -u CONFIG_AUTH_HEADER -u CONFIG_URL \
            NPPS4_CONFIG="$config_file" PYTHONPATH="$source" "${isolated_settings[@]}" \
            "$interpreter" "$source/main.py" -H 127.0.0.1 -p "$port" -w 1
    ) >"$preflight_dir/startup.log" 2>&1 &
    preflight_pid=$!
    deadline=$(( SECONDS + preflight_timeout ))
    while kill -0 "$preflight_pid" 2>/dev/null; do
        if (( SECONDS >= deadline )); then
            preflight_failure="Startup timed out after $preflight_timeout seconds"
            break
        fi
        if http_status=$(curl -q --silent --noproxy '*' --max-time 1 \
                --output "$preflight_dir/server-info.json" --write-out '%{http_code}' \
                "http://127.0.0.1:$port/server_info.json") &&
           [[ $http_status == 200 ]] && valid_server_info "$preflight_dir/server-info.json" &&
           kill -0 "$preflight_pid" 2>/dev/null; then
            if (( SECONDS < deadline )); then
                stop_preflight
                return 0
            fi
            preflight_failure="Startup timed out after $preflight_timeout seconds"
            break
        fi
        sleep 0.2
    done

    if [[ $preflight_failure == 'Could not prepare isolated startup' ]]; then
        preflight_failure='Server exited before it became ready'
    fi
    stop_preflight
    log_diagnostics "$preflight_dir/startup.log"
    return 1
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
    ' "$scratch/response-headers"
}

fetch_config() {
    local http_status downloaded_config="$scratch/config-download"
    local -a request_headers=() curl_options=()
    [[ -z $config_auth_header ]] || request_headers+=("$config_auth_header")
    if [[ -f $config ]]; then
        [[ -z $etag ]] || request_headers+=("If-None-Match: $etag")
        [[ -z $last_modified ]] || request_headers+=("If-Modified-Since: $last_modified")
    fi
    if (( ${#request_headers[@]} )); then
        curl_options+=(--header @-)
    fi
    if [[ -z $config_auth_header ]]; then
        curl_options+=(--location --max-redirs 5)
    fi

    if ! http_status=$(
        curl -q --silent --proto '=http,https' --connect-timeout 10 --max-time 30 \
            "${curl_options[@]}" --dump-header "$scratch/response-headers" --output "$downloaded_config" \
            --write-out '%{http_code}' --url "$CONFIG_URL" 2>/dev/null <<HEADERS
$(IFS=$'\n'; printf '%s' "${request_headers[*]}")
HEADERS
    ); then
        log 'Config download failed.'
        return 1
    fi

    case $http_status in
        304)
            rm -f -- "$candidate"
            ;;
        200)
            local response_etag response_last_modified
            response_etag=$(response_header etag) || return 1
            response_last_modified=$(response_header last-modified) || return 1
            install -m 0600 -- "$downloaded_config" "$candidate" || return 1
            candidate_etag=$response_etag
            candidate_last_modified=$response_last_modified
            ;;
        *)
            log "Config download returned HTTP $http_status."
            return 1
            ;;
    esac
}

write_preflight_status() {
    local status=$1 fingerprint=$2 revision=$3 reason=$4
    local status_file="$runtime/preflight-status.json"
    python - "$status" "$fingerprint" "$revision" "$(stamp)" "$reason" "$preflight_enabled" >"$status_file.tmp" <<'PYTHON' &&
import json
import sys

status, fingerprint, revision, checked_at, reason, enabled = sys.argv[1:]
print(json.dumps({
    "status": status,
    "fingerprint": fingerprint,
    "revision": revision,
    "checked_at": checked_at,
    "reason": reason,
    "enabled": enabled == "true",
}, indent=2))
PYTHON
        mv -f -- "$status_file.tmp" "$status_file"
}

read_failed_fingerprint() {
    python - "$runtime/preflight-status.json" "$preflight_enabled" <<'PYTHON'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as status_file:
        status = json.load(status_file)
except (OSError, ValueError):
    sys.exit(0)

if isinstance(status, dict) and status.get("status") == "failed" and status.get("enabled") == (sys.argv[2] == "true"):
    print(status.get("fingerprint", ""))
PYTHON
}

reject_candidate() {
    local fingerprint=$1 revision=$2 reason=$3
    failed_fingerprint=$fingerprint
    write_preflight_status failed "$fingerprint" "$revision" "$reason" || log 'Could not record preflight status.'
    log "Preflight blocked Git revision $revision. $reason."
}

accept_config() {
    local config_hash=$1 current_hash=''
    [[ -f $candidate ]] || return 0
    if [[ -f $config ]]; then
        current_hash=$(digest "$config") || return 1
    fi
    if [[ $config_hash == "$current_hash" ]]; then
        rm -f -- "$candidate" || return 1
    else
        mv -f -- "$candidate" "$config" || return 1
        atomic_write "$runtime/config-updated.txt" "$(stamp)" || return 1
        log 'Installed validated config.'
    fi
    etag=$candidate_etag
    last_modified=$candidate_last_modified
}

restore_readiness() {
    local revision requirements_hash config_hash
    [[ -f $app/main.py && ! -f $app/.git/npps4-initial-checkout && -f $config ]] || return 1
    revision=$(git -C "$app" rev-parse HEAD 2>/dev/null) || return 1
    requirements_hash=$(digest "$app/requirements.txt") || return 1
    config_hash=$(digest "$config") || return 1
    if [[ $applied_fingerprint == "$revision/$requirements_hash/$config_hash/$python_version" ]] &&
       dependencies_ready "$requirements_hash"; then
        touch "$ready_file"
    fi
}

activate_candidate() {
    local revision=$1 branch=$2 requirements_hash=$3 config_hash=$4 fingerprint=$5
    if ! dependencies_ready "$requirements_hash"; then
        # An interrupted live install must be retried even if this watcher restarts.
        rm -f -- "$runtime/requirements.sha256" || return 1
        log 'Installing verified dependencies in the live environment.'
        run_with_diagnostics env -u NPPS_KEY_PASSWORD python -m venv "$venv" || return 1
        install_candidate_wheels "$venv" || return 1
        atomic_write "$runtime/requirements.sha256" "$requirements_hash" || return 1
    fi
    apply_source "$revision" "$branch" || return 1
    accept_config "$config_hash" || return 1

    local previous_revision=''
    if [[ -f $runtime/git-revision.txt ]]; then
        read -r previous_revision _ < "$runtime/git-revision.txt" || :
    fi
    if [[ $revision != "$previous_revision" ]]; then
        atomic_write "$runtime/git-revision.txt" "$revision $(stamp)" || return 1
    fi
    if [[ $fingerprint != "$applied_fingerprint" ]]; then
        atomic_write "$runtime/restart.token" "$fingerprint $(stamp)" || return 1
        applied_fingerprint=$fingerprint
        log "Deployment ready at Git revision $revision."
    fi
}

process_candidate() {
    local revision=$target_revision branch=$target_branch config_file=$config
    local config_hash requirements_hash fingerprint source candidate_venv=$venv status reason
    if [[ -f $candidate ]]; then
        config_file=$candidate
    fi
    [[ -n $revision && -f $config_file ]] || return 0

    config_hash=$(digest "$config_file") || return 1
    if ! git -C "$app" show "$revision:requirements.txt" >"$scratch/requirements.txt" 2>/dev/null; then
        requirements_hash=missing
    else
        requirements_hash=$(digest "$scratch/requirements.txt") || return 1
    fi
    fingerprint="$revision/$requirements_hash/$config_hash/$python_version"
    if [[ $fingerprint == "$failed_fingerprint" ]]; then
        return 0
    fi
    if [[ -z $failed_fingerprint && $fingerprint == "$applied_fingerprint" && -f $ready_file ]] &&
       [[ $(git -C "$app" branch --show-current) == "$branch" ]] &&
       dependencies_ready "$requirements_hash"; then
        accept_config "$config_hash"
        return
    fi
    failed_fingerprint=''

    if [[ $requirements_hash == missing ]]; then
        reject_candidate "$fingerprint" "$revision" 'Candidate requirements.txt is missing'
        return 1
    fi
    stage_dir=$(mktemp -d "$scratch/candidate.XXXXXX") || return 1
    source=$stage_dir/source
    if ! git -C "$app" worktree add --detach "$source" "$revision"; then
        reject_candidate "$fingerprint" "$revision" 'Could not stage the source checkout'
        return 1
    fi
    if ! dependencies_ready "$requirements_hash"; then
        candidate_venv=$stage_dir/venv
        log 'Installing candidate dependencies in an isolated environment.'
        if ! stage_dependencies "$candidate_venv" "$source"; then
            reject_candidate "$fingerprint" "$revision" 'Could not install candidate dependencies'
            return 1
        fi
    fi
    if ! validate_config "$source" "$candidate_venv/bin/python" "$config_file"; then
        reject_candidate "$fingerprint" "$revision" 'Config validation failed'
        return 1
    fi

    if [[ $preflight_enabled == true ]]; then
        log "Checking startup for Git revision $revision."
        if ! run_preflight "$source" "$candidate_venv/bin/python" "$config_file"; then
            reject_candidate "$fingerprint" "$revision" "$preflight_failure"
            return 1
        fi
        status=passed
        reason='Server returned valid server info'
    else
        status=skipped
        reason='Startup preflight disabled'
    fi

    if ! activate_candidate "$revision" "$branch" "$requirements_hash" "$config_hash" "$fingerprint"; then
        log 'Could not apply the verified update. Activation will be retried.'
        return 1
    fi
    write_preflight_status "$status" "$fingerprint" "$revision" "$reason" || log 'Could not record preflight status.'
    touch "$ready_file"
}

python_version=$(python -c 'import platform; print(platform.python_version())')
rm -f -- "$candidate"
target_revision=
target_branch=
applied_fingerprint=
if [[ -f $runtime/restart.token ]]; then
    read -r applied_fingerprint _ < "$runtime/restart.token" || :
fi
failed_fingerprint=$(read_failed_fingerprint)
restore_readiness || :
etag=
last_modified=
candidate_etag=
candidate_last_modified=
next_git=0
next_config=0
while :; do
    now=$SECONDS
    if (( now >= next_git )); then
        next_git=$(( now + git_interval ))
        refresh_revision || :
    fi
    if (( now >= next_config )); then
        next_config=$(( now + config_interval ))
        fetch_config || :
    fi
    process_candidate || :
    clear_staging

    next_poll=$next_git
    if (( next_config < next_poll )); then
        next_poll=$next_config
    fi
    delay=$(( next_poll - SECONDS ))
    if (( delay < 1 )); then
        delay=1
    fi
    sleep "$delay" &
    wait "$!" || :
done
