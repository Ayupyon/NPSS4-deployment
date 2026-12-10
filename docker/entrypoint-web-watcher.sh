#!/usr/bin/env bash
set -euo pipefail
umask 022
export LC_ALL=C

dist=/srv/web-dist
runtime=/runtime
ready_file=/tmp/npps4-web-watcher-ready
revision_file=$runtime/web-revision.txt
manifest_file=.release-manifest.json
interval=${WEB_POLL_INTERVAL:-120}
auth_header=${WEB_AUTH_HEADER:-}

log() {
    printf '[web-watcher] %s\n' "$*" >&2
}

if [[ ! $interval =~ ^[1-9][0-9]{0,8}$ || -z ${WEB_MANIFEST_URL:-} ||
      $auth_header == *[$'\r\n']* ]]; then
    log 'Set WEB_MANIFEST_URL, a positive WEB_POLL_INTERVAL, and at most one WEB_AUTH_HEADER.'
    exit 1
fi

mkdir -p -- "$dist/releases"
exec 9>"$dist/.web-watcher.lock"
flock -n 9 || { log 'Another web watcher is using the release volume.'; exit 1; }
scratch=$(mktemp -d)
pending_release=

valid_release() {
    # Recognize releases from both the Git builder and the artifact watcher.
    [[ $1 =~ ^[[:xdigit:]]{7,64}-[[:alnum:]_.-]+$ &&
       -f $dist/releases/$1/index.html && -s $dist/releases/$1/index.html ]]
}

current_release() {
    local target
    target=$(readlink -- "$dist/current") || return 1
    [[ $target == releases/* ]] && valid_release "${target#releases/}" || return 1
    printf '%s\n' "${target#releases/}"
}

previous_release() {
    local active=$1 position=$2 target
    target=$(readlink -- "$dist/releases/$active/.previous-$position") || return 1
    [[ $target == ../* ]] && valid_release "${target#../}" || return 1
    printf '%s\n' "${target#../}"
}

discard_pending_release() {
    if [[ -n $pending_release && ${pending_release##*/} != "$(current_release || :)" ]]; then
        rm -rf -- "$pending_release"
    fi
    pending_release=
}

cleanup() {
    discard_pending_release
    rm -f -- "$ready_file" "$dist/current.next"
    rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 0' TERM INT
rm -f -- "$ready_file" "$dist/current.next"

fetch_file() {
    local url=$1 destination=$2 request_etag=${3:-}
    local -a options=() request_headers=()
    if [[ -n $auth_header ]]; then
        request_headers+=("$auth_header")
    else
        options+=(--location --max-redirs 5)
    fi
    [[ -z $request_etag ]] || request_headers+=("If-None-Match: $request_etag")
    printf '%s\n' "${request_headers[@]}" |
        curl -q --silent --proto '=http,https' --connect-timeout 10 --max-time 120 \
            "${options[@]}" --header @- --dump-header "$scratch/headers" \
            --output "$destination" --write-out '%{http_code}' --url "$url" 2>/dev/null
}

validate_manifest() {
    jq -e -s '
        length == 1 and (.[0] |
            (.revision | test("^[0-9a-f]{40}\\z")) and
            (.built_at | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\\.[0-9]+)?(Z|\\+00:00)\\z") and
                (sub("(\\.[0-9]+)?(Z|\\+00:00)$"; "Z") as $timestamp |
                    ($timestamp | fromdateiso8601 | todateiso8601) == $timestamp)) and
            .base_path == "/admin/" and
            (.filename | test("^[A-Za-z0-9_][A-Za-z0-9_.-]*\\.zip\\z") and (contains("..") | not)) and
            (.sha256 | test("^[0-9a-f]{64}\\z")))
    ' "$scratch/manifest.json" >/dev/null 2>&1
}

validate_archive() {
    local archive=$1 entry
    unzip -tq "$archive" >/dev/null 2>&1 &&
        unzip -Z -l "$archive" > "$scratch/modes" 2>/dev/null &&
        unzip -Z -1 "$archive" > "$scratch/entries" 2>/dev/null || return 1
    if grep -q '^l' "$scratch/modes"; then
        return 1
    fi
    while IFS= read -r entry; do
        case $entry in
            ''|/*|[A-Za-z]:*|*\\*|.previous-*|"$manifest_file"*) return 1 ;;
        esac
        case "/$entry/" in
            */../*|*/./*) return 1 ;;
        esac
    done < "$scratch/entries"
}

link_previous_releases() {
    local active=$1 previous
    [[ -n $active ]] || return 0
    ln -sT -- "../$active" "$pending_release/.previous-1" || return 1
    if previous=$(previous_release "$active" 1); then
        ln -sT -- "../$previous" "$pending_release/.previous-2" || return 1
    fi
}

prune_releases() {
    local active=$1 directory name previous older
    previous=$(previous_release "$active" 1 || :)
    older=$(previous_release "$active" 2 || :)
    for directory in "$dist/releases/"*; do
        name=${directory##*/}
        if [[ -d $directory && $name != "$active" && $name != "$previous" && $name != "$older" ]]; then
            rm -rf -- "$directory" || return 1
        fi
    done
}

publish_archive() {
    local active=$1 archive=$2 release_name
    release_name="${revision:0:12}-$(date -u +'%Y%m%dT%H%M%S%NZ')-${sha256:0:12}"
    mkdir -- "$dist/releases/$release_name" || return 1
    pending_release=$dist/releases/$release_name
    unzip -q "$archive" -d "$pending_release" >/dev/null 2>&1 &&
        [[ -f $pending_release/index.html && -s $pending_release/index.html && -d $pending_release/assets ]] &&
        cp -- "$scratch/manifest.json" "$pending_release/$manifest_file" &&
        chmod -R a+rX -- "$pending_release" &&
        link_previous_releases "$active" &&
        ln -sT -- "releases/$release_name" "$dist/current.next" &&
        mv -Tf -- "$dist/current.next" "$dist/current" || return 1
    pending_release=
    prune_releases "$release_name" || log 'Could not prune previous releases.'
}

record_revision() {
    local current_revision=$1
    local recorded=''
    if [[ -f $revision_file ]]; then
        read -r recorded _ < "$revision_file" || :
    fi
    if [[ $recorded != "$current_revision" ]]; then
        printf '%s %s\n' "$current_revision" "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" > "$revision_file.tmp"
        mv -f -- "$revision_file.tmp" "$revision_file"
    fi
    touch "$ready_file"
}

write_status() {
    local status=$1 reason=$2
    jq -n --arg status "$status" --arg reason "$reason" --arg revision "$revision" \
        --arg checked_at "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" --arg sha256 "$sha256" \
        '{ $status, $reason, $revision, $checked_at, $sha256, base_path: "/admin/" }' \
        > "$runtime/web-deploy-status.json.tmp"
    mv -f -- "$runtime/web-deploy-status.json.tmp" "$runtime/web-deploy-status.json"
    if [[ $status == retrying ]]; then
        log "$reason"
    fi
}

download_archive() {
    local active=$1 manifest_url archive_url http_status checksum
    manifest_url=${WEB_MANIFEST_URL%%[?#]*}
    archive_url=${WEB_ARCHIVE_URL:-${manifest_url%/*}/$filename}
    if ! http_status=$(fetch_file "$archive_url" "$scratch/archive.zip"); then
        write_status retrying 'Archive download failed'
        return 1
    fi
    if [[ $http_status != 200 ]]; then
        write_status retrying "Archive download returned HTTP $http_status"
        return 1
    fi

    if ! checksum=$(sha256sum < "$scratch/archive.zip") || [[ ${checksum%% *} != "$sha256" ]]; then
        write_status retrying 'SHA-256 mismatch for the release archive'
        return 1
    fi
    if ! validate_archive "$scratch/archive.zip"; then
        write_status retrying 'Invalid or unsafe ZIP archive'
        return 1
    fi
    if ! publish_archive "$active" "$scratch/archive.zip"; then
        discard_pending_release
        rm -f -- "$dist/current.next"
        write_status retrying 'Could not publish the archive with index.html and assets/'
        return 1
    fi
}

poll_web() {
    local active http_status active_sha cached_manifest manifest_etag result=unchanged
    active=$(current_release || :)
    revision='' sha256=''
    if ! http_status=$(fetch_file "$WEB_MANIFEST_URL" "$scratch/manifest.json" "${active:+$etag}"); then
        write_status retrying 'Manifest download failed'
        return
    fi
    if [[ $http_status == 304 && -n $active && -n $etag ]]; then
        if cached_manifest=$(jq -er '
            [.revision, .sha256] | select(all(type == "string" and length > 0)) | @tsv
        ' "$dist/current/$manifest_file" 2>/dev/null); then
            IFS=$'\t' read -r revision sha256 <<< "$cached_manifest"
            write_status unchanged 'Release is current'
            return
        fi
        etag=''
        if ! http_status=$(fetch_file "$WEB_MANIFEST_URL" "$scratch/manifest.json"); then
            write_status retrying 'Manifest download failed'
            return
        fi
    fi
    if [[ $http_status != 200 ]]; then
        write_status retrying "Manifest download returned HTTP $http_status"
        return
    fi
    if ! validate_manifest; then
        write_status retrying 'Invalid release manifest'
        return
    fi
    manifest_etag=$(awk '
        /^HTTP\// { value = "" }
        tolower($0) ~ /^etag:/ {
            value = substr($0, 6)
            sub(/^[ \t]+/, "", value)
            sub(/[ \t\r]+$/, "", value)
        }
        END { print value }
    ' "$scratch/headers")
    IFS=$'\t' read -r revision sha256 filename < <(
        jq -r '[.revision, .sha256, .filename] | @tsv' "$scratch/manifest.json"
    )
    active_sha=$(jq -r '.sha256 // empty' "$dist/current/$manifest_file" 2>/dev/null || :)
    if [[ $active_sha != "$sha256" ]]; then
        if ! download_archive "$active"; then
            return
        fi
        result=updated
        log "Published $revision."
    else
        # A new manifest can describe identical archive bytes.
        cp -- "$scratch/manifest.json" "$dist/current/$manifest_file.tmp"
        mv -Tf -- "$dist/current/$manifest_file.tmp" "$dist/current/$manifest_file"
    fi
    record_revision "$revision"
    # The archive fetch overwrites the header file, so retain the manifest ETag
    # separately before the archive is fetched.
    etag=$manifest_etag
    write_status "$result" 'Release is current'
}

etag=
if active=$(current_release); then
    revision=$(jq -r '.revision // empty' "$dist/current/$manifest_file" 2>/dev/null || :)
    record_revision "${revision:-${active%%-*}}"
    prune_releases "$active" || log 'Could not prune previous releases.'
fi
while :; do
    poll_web
    sleep "$interval" &
    wait "$!"
done
