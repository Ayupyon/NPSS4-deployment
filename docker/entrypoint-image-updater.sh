#!/usr/bin/env bash
set -euo pipefail
umask 022

runtime=/runtime
deploy=/deploy
interval=${IMAGE_POLL_INTERVAL:-120}
services=(npps4 admin-api config-watcher)

log() {
    printf '[image-updater] %s\n' "$*" >&2
}

if [[ ! $interval =~ ^[1-9][0-9]{0,8}$ || -z ${SERVER_IMAGE:-} ]]; then
    log 'Set SERVER_IMAGE and a positive IMAGE_POLL_INTERVAL.'
    exit 1
fi

discover_project() {
    local self labels project config_files host_mount file relative
    local -a files
    self=$(docker inspect "$HOSTNAME" 2>/dev/null) || self='[]'
    labels=$(jq -c '.[0].Config.Labels // {}' <<< "$self")
    project=$(jq -r '."com.docker.compose.project" // empty' <<< "$labels")
    host_working_dir=$(jq -r '."com.docker.compose.project.working_dir" // empty' <<< "$labels")
    config_files=$(jq -r '."com.docker.compose.project.config_files" // empty' <<< "$labels")
    host_mount=$(jq -r '.[0].Mounts[]? | select(.Destination == "/deploy") | .Source' <<< "$self")
    project=${project:-${COMPOSE_PROJECT_NAME:-}}
    host_working_dir=${host_working_dir:-${DEPLOY_HOST_DIR:-$host_mount}}
    config_files=${config_files:-$host_working_dir/docker-compose.yml}
    host_working_dir=${host_working_dir//\\//}
    host_project_dir=$host_working_dir
    if [[ $host_project_dir =~ ^([a-zA-Z]):(/.*)$ ]]; then
        # Docker Desktop's Linux daemon exposes Windows drive mounts here.
        host_project_dir="/run/desktop/mnt/host/${BASH_REMATCH[1],,}${BASH_REMATCH[2]}"
        if [[ $host_mount == /* ]]; then
            host_project_dir=$host_mount
        fi
    fi
    if [[ -z $project || $host_project_dir != /* || ! -f $deploy/.env ]]; then
        log 'Could not locate the Compose project, host deploy directory, or .env.'
        return 1
    fi

    # The Compose files and env file are read inside this container. Compose
    # resolves relative bind sources using the daemon host project directory.
    compose=(docker compose -p "$project" --project-directory "$host_project_dir" --env-file "$deploy/.env")
    IFS=, read -r -a files <<< "$config_files"
    for file in "${files[@]}"; do
        file=${file//\\//}
        relative=${file#"$host_working_dir"/}
        if [[ $relative == "$file" || ! -f $deploy/$relative ]]; then
            log 'Compose project files must be inside the mounted deploy directory.'
            return 1
        fi
        compose+=(-f "$deploy/$relative")
    done
}

write_status() {
    local status=$1 reason=$2
    jq -n --arg status "$status" --arg reason "$reason" \
        --arg checked_at "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" --arg image "$SERVER_IMAGE" \
        --arg image_id "$image_id" --arg revision "$revision" --arg digest "$digest" \
        '{ $status, $reason, $checked_at, $image, $image_id, $revision, $digest }' \
        > "$runtime/image-update-status.json.tmp"
    mv -f -- "$runtime/image-update-status.json.tmp" "$runtime/image-update-status.json"
    if [[ $status == retrying || $status == incompatible || $status == rollout_failed ]]; then
        log "$reason"
    fi
}

inspect_services() {
    local service container state running running_id
    services_running=0
    services_current=0
    running_image_ids=()
    outdated_service=false
    for service in "${services[@]}"; do
        container=$("${compose[@]}" ps --all --quiet "$service" 2>/dev/null) || return 1
        [[ -n $container ]] || continue
        state=$(docker inspect --format '{{.State.Running}} {{.Image}}' "$container" 2>/dev/null) || return 1
        read -r running running_id <<< "$state"
        if [[ $running_id != "$image_id" ]]; then
            outdated_service=true
        fi
        if [[ $running == true ]]; then
            services_running=$((services_running + 1))
            running_image_ids+=("$running_id")
            if [[ $running_id == "$image_id" ]]; then
                services_current=$((services_current + 1))
            fi
        fi
    done
}

validate_candidate() {
    # The daemon reads these paths on the host. The validator runs with the
    # exact image ID returned by inspect, even if the registry tag moves.
    local host_path
    # Quote the paths for Docker's CSV mount parser and require the bind
    # sources to exist. A missing host path must fail validation.
    host_path=${host_project_dir//\"/\"\"}
    docker run --rm --pull never --network none \
        --env NPPS_KEY_PASSWORD \
        --mount "type=bind,\"source=$host_path/config\",target=/config,readonly" \
        --mount "type=bind,\"source=$host_path/keys\",target=/keys,readonly" \
        --mount "type=bind,\"source=$host_path/docker/entrypoint-config-watcher.sh\",target=/validate-config.sh,readonly" \
        "$image_id" /bin/bash -c 'if [[ -e /config/config.toml ]]; then /bin/bash /validate-config.sh --validate /config/config.toml; fi' \
        >/dev/null 2>&1
}

validate_startup() (
    exec 9>>"$runtime/.config-watcher.lock"
    flock -w 10 9 || { log 'Config watcher lock is busy'; return 1; }
    image_id=$(docker image inspect --format '{{.Id}}' "$SERVER_IMAGE") || return 1
    if ! validate_candidate; then
        log 'Candidate image could not validate the active config and server key'
        return 1
    fi
    if [[ $(docker image inspect --format '{{.Id}}' "$SERVER_IMAGE") != "$image_id" ]]; then
        log 'Server image tag changed during validation; run start again'
        return 1
    fi
    log 'Candidate server image validated against the active config and server key.'
)

record_revision() {
    local record="${revision:-unknown}" file=$runtime/server-image-revision.txt
    if [[ -n $digest ]]; then
        record+=" $digest"
    fi
    if [[ ! -f $file || $(<"$file") != "$record" ]]; then
        printf '%s\n' "$record" > "$file.tmp"
        mv -f -- "$file.tmp" "$file"
    fi
}

apply_image() (
    local result=unchanged retry_rollout=false old_id
    local -A old_image_ids=()
    exec 9>>"$runtime/.config-watcher.lock"
    flock -w 10 9 || { write_status retrying 'Config watcher lock is busy'; return 0; }
    if ! inspect_services; then
        write_status retrying 'Could not inspect the server services'
        return
    fi
    if jq -e --arg image_id "$image_id" '
        .image_id == $image_id and .status == "rollout_failed"
    ' "$runtime/image-update-status.json" >/dev/null 2>&1; then
        retry_rollout=true
    fi
    if [[ $retry_rollout == true || ( $outdated_service == true && $services_running -gt 0 ) ]] &&
       (( services_current != ${#services[@]} )); then
        if ! validate_candidate; then
            write_status incompatible 'Candidate image could not validate the active config and server key'
            return
        fi
        if [[ $(docker image inspect --format '{{.Id}}' "$SERVER_IMAGE" 2>/dev/null) != "$image_id" ]]; then
            write_status retrying 'Server image tag changed during validation'
            return
        fi

        for old_id in "${running_image_ids[@]}"; do
            old_image_ids["$old_id"]=1
        done
        if ! "${compose[@]}" up -d --no-build --no-deps --pull never --force-recreate "${services[@]}" \
                >/dev/null 2>&1 ||
           ! inspect_services || (( services_current != ${#services[@]} )); then
            write_status rollout_failed 'Could not recreate all server services with the candidate image'
            return
        fi
        for old_id in "${!old_image_ids[@]}"; do
            # Docker can remove a singly tagged image by ID without --force.
            if [[ $old_id != "$image_id" &&
                  $(docker image inspect --format '{{len .RepoTags}}' "$old_id" 2>/dev/null) == 0 ]]; then
                docker image rm "$old_id" >/dev/null 2>&1 || :
            fi
        done
        result=updated
        log 'Recreated npps4, admin-api, and config-watcher.'
    elif (( services_current != ${#services[@]} )); then
        write_status idle 'Server services are starting or stopped'
        return
    fi
    record_revision
    write_status "$result" 'Server services are using the pulled image'
)

poll_image() {
    local metadata
    image_id='' revision='' digest=''
    if ! docker pull --quiet "$SERVER_IMAGE" >/dev/null 2>&1 ||
       ! metadata=$(docker image inspect "$SERVER_IMAGE" 2>/dev/null); then
        write_status retrying 'Could not pull or inspect the server image'
        return
    fi
    image_id=$(jq -er '.[0].Id' <<< "$metadata")
    revision=$(jq -r '.[0].Config.Labels."org.opencontainers.image.revision" // empty' <<< "$metadata")
    digest=$(jq -r '(.[0].RepoDigests[0] // empty) | select(contains("@")) | split("@") | last' <<< "$metadata")

    apply_image
}

discover_project
if [[ ${1:-} == --validate-startup ]]; then
    validate_startup
    exit
fi
trap 'exit 0' TERM INT
while :; do
    poll_image
    sleep "$interval" &
    wait "$!"
done
