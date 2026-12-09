#!/usr/bin/env bash
set -euo pipefail
umask 022

repo=/web-repo
dist=/srv/web-dist
runtime=/runtime
ready_file=/tmp/npps4-web-watcher-ready
status_file=$runtime/web-build-status.json
revision_file=$runtime/web-git-revision.txt
git_branch=${WEB_GIT_BRANCH:-main}
git_interval=${WEB_GIT_POLL_INTERVAL:-60}
git_reset_hard=${WEB_GIT_RESET_HARD:-false}
web_base_path=${WEB_BASE_PATH-/admin/}

log() {
    printf '[web-watcher] %s\n' "$*" >&2
}

fail() {
    log "$*"
    exit 1
}

[[ -n ${WEB_GIT_REPO_URL:-} ]] || fail 'Set WEB_GIT_REPO_URL.'
[[ $git_interval =~ ^[1-9][0-9]{0,8}$ ]] || fail 'WEB_GIT_POLL_INTERVAL must be positive whole seconds.'
if [[ $git_branch == -* ]] || ! git check-ref-format "refs/heads/$git_branch"; then
    fail 'WEB_GIT_BRANCH must name a valid branch.'
fi
[[ $git_reset_hard == true || $git_reset_hard == false ]] || fail 'WEB_GIT_RESET_HARD must be true or false.'
if [[ $web_base_path != /* || $web_base_path != */ ||
      $web_base_path == *[?#[:space:][:cntrl:]]* || $web_base_path == *..* ||
      $web_base_path == *//* || $web_base_path == *\\* ]]; then
    fail 'WEB_BASE_PATH must be an absolute URL path with a trailing slash, such as /admin/.'
fi
[[ $WEB_GIT_REPO_URL != *[?#[:space:][:cntrl:]]* && $WEB_GIT_REPO_URL != -* ]] ||
    fail 'Use a Git URL without embedded credentials, queries, or fragments.'
if [[ $WEB_GIT_REPO_URL == *://* ]]; then
    authority=${WEB_GIT_REPO_URL#*://}
    authority=${authority%%/*}
    [[ $authority != *@* ]] || fail 'Use a Git URL without embedded credentials, queries, or fragments.'
fi
if [[ -n ${WEB_GIT_AUTH_TOKEN:-} ]]; then
    [[ $WEB_GIT_REPO_URL == https://* && $WEB_GIT_REPO_URL != *"$WEB_GIT_AUTH_TOKEN"* ]] ||
        fail 'Use an HTTPS Git URL and supply the token only through WEB_GIT_AUTH_TOKEN.'
fi

mkdir -p -- "$repo" "$dist/releases" "$runtime"
exec 9>"$dist/.web-watcher.lock"
flock -n 9 || fail 'Another web watcher is using the release volume.'
rm -f -- "$ready_file"
scratch=$(mktemp -d)
sleep_pid=
pending_release=

valid_release() {
    [[ $1 =~ ^[0-9a-f]{40}([0-9a-f]{24})?-[^/]+$ && -f $dist/releases/$1/index.html ]]
}

current_release() {
    local target
    target=$(readlink -- "$dist/current") || return 1
    [[ $target == releases/* ]] || return 1
    valid_release "${target#releases/}" || return 1
    printf '%s\n' "${target#releases/}"
}

previous_release() {
    local active=$1 position=$2 target
    [[ -n $active ]] || return 1
    target=$(readlink -- "$dist/releases/$active/.previous-$position") || return 1
    [[ $target == ../* ]] || return 1
    valid_release "${target#../}" || return 1
    printf '%s\n' "${target#../}"
}

discard_pending_release() {
    if [[ -n $pending_release && ${pending_release##*/} != "$(current_release || :)" ]]; then
        rm -rf -- "$pending_release"
    fi
    pending_release=
}

# ShellCheck cannot follow the EXIT trap to this function.
# shellcheck disable=SC2329
cleanup() {
    if [[ -n $sleep_pid ]]; then
        kill -TERM "$sleep_pid" 2>/dev/null || :
        wait "$sleep_pid" 2>/dev/null || :
    fi
    discard_pending_release
    rm -f -- "$ready_file" "$dist/current.next"
    rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 0' TERM INT

export LC_ALL=C GIT_TERMINAL_PROMPT=0
unset GIT_ASKPASS
if [[ -n ${WEB_GIT_AUTH_TOKEN:-} ]]; then
    export GIT_ASKPASS="$scratch/git-askpass"
    cat > "$GIT_ASKPASS" <<'ASKPASS'
#!/usr/bin/env bash
case $1 in
    Username*) printf '%s\n' x-access-token ;;
    Password*) printf '%s\n' "$WEB_GIT_AUTH_TOKEN" ;;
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

write_build_status() {
    local status=$1 revision=$2 reason=$3
    node - "$status" "$revision" "$(stamp)" "$reason" "$web_base_path" \
        "$failed_revision" "$failed_reason" > "$status_file.tmp" <<'NODE' &&
const [status, revision, checked_at, reason, base_path, failed_revision, failed_reason] = process.argv.slice(2);
console.log(JSON.stringify({ status, revision, checked_at, reason, base_path, failed_revision, failed_reason }, null, 2));
NODE
        mv -f -- "$status_file.tmp" "$status_file" || return 1
    reported_status=$status
    reported_revision=$revision
}

read_build_status() {
    node - "$status_file" "$web_base_path" <<'NODE'
const fs = require('node:fs');
const [file, basePath] = process.argv.slice(2);
const revisionPattern = /^[0-9a-f]{40}([0-9a-f]{24})?$/;
const buildFailureReasons = ['Type check failed', 'Vite build failed or did not produce index.html'];
try {
    const status = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (status?.base_path === basePath && /^(passed|failed|pending|retrying|blocked)$/.test(status.status)) {
        const revision = revisionPattern.test(status.revision) ? status.revision : '';
        // Older status files stored both build failures and transient errors as "failed".
        const failureRevision = status.failed_revision ?? (status.status === 'failed' ? revision : '');
        const failureReason = status.failed_reason ?? status.reason;
        const buildFailed = revisionPattern.test(failureRevision) && buildFailureReasons.includes(failureReason);
        console.log([status.status, revision, buildFailed ? failureRevision : '', buildFailed ? failureReason : ''].join('|'));
    }
} catch (error) {
    if (!(error instanceof SyntaxError) && error.code !== 'ENOENT') throw error;
}
NODE
}

remote_git() {
    timeout --foreground 90s git -c credential.helper= -c http.followRedirects=false "$@" >/dev/null 2>&1
}

fetch_revision() {
    # Initialize in place so retries can reuse Git objects in the named volume.
    if [[ ! -d .git ]]; then
        git init --quiet || return 1
    fi
    if ! git remote set-url origin "$WEB_GIT_REPO_URL" >/dev/null 2>&1; then
        git remote add origin "$WEB_GIT_REPO_URL" >/dev/null 2>&1 || return 1
    fi
    remote_git fetch --quiet origin "refs/heads/$git_branch" || return 1
    git rev-parse --verify 'FETCH_HEAD^{commit}'
}

run_build_step() {
    local result
    if env -u WEB_GIT_AUTH_TOKEN -u GIT_ASKPASS "$@" > "$scratch/build.log" 2>&1; then
        return 0
    else
        result=$?
    fi
    node - "$scratch/build.log" >&2 <<'NODE'
const fs = require('node:fs');
const token = process.env.WEB_GIT_AUTH_TOKEN;
let output = fs.readFileSync(process.argv[2], 'utf8');
if (token) output = output.split(token).join('[redacted]');
console.error(output.trimEnd().split('\n').slice(-20).join('\n'));
NODE
    return "$result"
}

ensure_dependencies() {
    local marker=.git/npps4-web-dependencies.sha256
    local hash installed_hash='' manifest_checksums node_version
    local -a manifests=(package.json)
    [[ ! -f package-lock.json ]] || manifests+=(package-lock.json)
    manifest_checksums=$(sha256sum -- "${manifests[@]}") || return 1
    node_version=$(node -v) || return 1
    hash=$(printf '%s\n' "$node_version" "$manifest_checksums" | sha256sum) || return 1
    hash=${hash%% *}
    if [[ -f $marker ]]; then
        installed_hash=$(<"$marker")
    fi
    if [[ -d node_modules && $installed_hash == "$hash" ]]; then
        return 0
    fi

    # An interrupted install must be retried even if node_modules already exists.
    rm -f -- "$marker" || return 1
    log 'Installing frontend dependencies.'
    if [[ -f package-lock.json ]]; then
        run_build_step npm ci --ignore-scripts || return 1
    else
        run_build_step npm install --ignore-scripts --package-lock=false || return 1
    fi
    atomic_write "$marker" "$hash"
}

reject_build() {
    local revision=$1 reason=$2
    failed_revision=$revision
    failed_reason=$reason
    write_build_status failed "$revision" "$reason" || log 'Could not record build status.'
    log "Build failed for Git revision $revision. $reason."
}

retry_update() {
    local revision=$1 reason=$2
    write_build_status retrying "$revision" "$reason" || log 'Could not record build status.'
    log "$reason. Will retry on the next poll."
}

run_compiler() {
    local revision=$1 reason=$2 result
    shift 2
    if run_build_step "$@"; then
        return 0
    else
        result=$?
    fi
    if (( result >= 126 )) ||
       grep -Eq 'EAI_AGAIN|ECONNREFUSED|ECONNRESET|ENETUNREACH|ENOTFOUND|ETIMEDOUT|ENOSPC' "$scratch/build.log"; then
        retry_update "$revision" 'Frontend compiler was interrupted or could not complete due to an environment error'
    else
        reject_build "$revision" "$reason"
    fi
    return 1
}

link_previous_releases() {
    local active=$1 previous
    [[ -n $active ]] || return 0
    # Publish the asset fallback links together with the new current release.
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

record_published_revision() {
    local revision=$1 recorded=''
    if [[ -f $revision_file ]]; then
        read -r recorded _ < "$revision_file" || :
    fi
    if [[ $recorded != "$revision" ]]; then
        atomic_write "$revision_file" "$revision $(stamp)" || return 1
    fi
    touch "$ready_file"
}

build_release() {
    local revision=$1
    # This checkout is dedicated to builds. The fast-forward policy is checked before entering it.
    if ! git clean -ffdx -e /node_modules/ >/dev/null 2>&1 ||
       ! git checkout --detach --force --quiet "$revision" >/dev/null 2>&1; then
        retry_update "$revision" 'Could not prepare the build checkout'
        return 1
    fi
    if ! ensure_dependencies; then
        retry_update "$revision" 'Could not install frontend dependencies'
        return 1
    fi

    if ! pending_release=$(mktemp -d "$dist/releases/$revision-$(date -u +'%Y%m%dT%H%M%SZ')-$base_digest.XXXXXX"); then
        retry_update "$revision" 'Could not create the release directory'
        return 1
    fi
    log "Building frontend at Git revision $revision."
    run_compiler "$revision" 'Type check failed' npx --no-install vue-tsc --noEmit || return 1
    run_compiler "$revision" 'Vite build failed or did not produce index.html' \
        npx --no-install vite build --base="$web_base_path" --outDir "$pending_release" || return 1
    if [[ ! -f $pending_release/index.html ]]; then
        reject_build "$revision" 'Vite build failed or did not produce index.html'
        return 1
    fi
}

process_update() {
    local revision active active_revision
    if ! revision=$(fetch_revision); then
        retry_update '' 'Could not fetch the frontend branch'
        return 1
    fi
    if [[ $revision == "$failed_revision" ]]; then
        if [[ $reported_status != failed || $reported_revision != "$revision" ]]; then
            write_build_status failed "$revision" "$failed_reason" || return 1
        fi
        return 0
    fi
    if [[ -n $failed_revision ]]; then
        # A different remote revision ends the suppression of the previous failure.
        failed_revision=
        failed_reason=
        write_build_status pending "$revision" 'New Git revision detected' ||
            log 'Could not record build status.'
    fi

    active=$(current_release || :)
    active_revision=${active%%-*}
    if [[ $active == "$revision"-*-"$base_digest".* ]]; then
        record_published_revision "$revision" || return 1
        if [[ $reported_status != passed || $reported_revision != "$revision" || ! -f $status_file ]]; then
            write_build_status passed "$revision" 'Build already published' || return 1
        fi
        return 0
    fi
    if [[ -n $active_revision && $git_reset_hard == false ]] &&
       ! git merge-base --is-ancestor "$active_revision" "$revision"; then
        write_build_status blocked "$revision" 'Git update is not a fast-forward' ||
            log 'Could not record build status.'
        log "Git update to $revision is not a fast-forward. Keeping the published release."
        return 1
    fi

    build_release "$revision" || return 1
    if ! link_previous_releases "$active" ||
       ! chmod 0755 -- "$pending_release" ||
       ! ln -sfnT -- "releases/${pending_release##*/}" "$dist/current.next" ||
       ! mv -Tf -- "$dist/current.next" "$dist/current"; then
        retry_update "$revision" 'Could not publish the release'
        return 1
    fi
    local published=${pending_release##*/}
    pending_release=
    record_published_revision "$revision" || log 'Could not record the published revision.'
    write_build_status passed "$revision" 'Build published' || log 'Could not record build status.'
    prune_releases "$published" || log 'Could not remove old releases.'
    log "Published Git revision $revision."
}

cd -- "$repo"
base_digest=$(printf '%s' "$web_base_path" | sha256sum)
base_digest=${base_digest:0:16}
previous_status=$(read_build_status)
IFS='|' read -r reported_status reported_revision failed_revision failed_reason <<< "$previous_status"
active_release=$(current_release || :)
if [[ -n $active_release ]]; then
    record_published_revision "${active_release%%-*}" || log 'Could not restore frontend readiness.'
fi
prune_releases "$active_release" || log 'Could not remove old releases.'

while :; do
    process_update || :
    discard_pending_release
    sleep "$git_interval" &
    sleep_pid=$!
    wait "$sleep_pid" || :
    sleep_pid=
done
