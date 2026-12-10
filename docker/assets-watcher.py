"""Install verified static resource releases and notify the server."""

import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import urllib.parse
import zipfile
from collections.abc import Callable
from pathlib import Path

_PATH_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GITHUB_DOWNLOAD = re.compile(r"/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/download/([^/]+)/([^/]+)")


class InvalidRelease(ValueError):
    """A release failed an explicit validation check."""


def log(message: str) -> None:
    print(f"[assets-watcher] {message}", flush=True)


def safe_token(value: object) -> bool:
    return isinstance(value, str) and ".." not in value and _PATH_TOKEN.fullmatch(value) is not None


def parse_manifest(path: Path) -> dict:
    manifest = json.loads(path.read_bytes())
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("schema_version")) is not int
        or manifest["schema_version"] != 1
        or not safe_token(manifest.get("revision"))
        or not isinstance(manifest.get("modules"), dict)
    ):
        raise InvalidRelease("Invalid release manifest")
    for name, module in manifest["modules"].items():
        if (
            not safe_token(name)
            or name == "manifest.json"
            or not isinstance(module, dict)
            or not safe_token(module.get("bundle"))
            or not module["bundle"].endswith(".zip")
            or not isinstance(module.get("sha256"), str)
            or not _SHA256.fullmatch(module["sha256"])
            or ("url" in module and not isinstance(module["url"], str))
        ):
            raise InvalidRelease("Invalid module in release manifest")
    return manifest


def url_origin(url: str) -> tuple[str, str | None, int | None]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise InvalidRelease("Invalid HTTP URL")
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def fetch(url: str, destination: Path, token: str, *, accept: str = "*/*") -> None:
    scheme, _, _ = url_origin(url)
    headers = f"Accept: {accept}\n"
    if token:
        headers += f"Authorization: Bearer {token}\n"
    result = subprocess.run(
        [
            "curl",
            "-q",
            "--silent",
            "--fail",
            "--location",
            "--max-redirs",
            "5",
            "--proto",
            "=http,https",
            "--proto-redir",
            "=https" if scheme == "https" else "=http,https",
            "--connect-timeout",
            "10",
            "--max-time",
            "120",
            "--header",
            "@-",
            "--url",
            url,
            "--output",
            str(destination),
            "--write-out",
            "%{http_code}",
        ],
        input=headers,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode or result.stdout != "200":
        raise OSError("Release download failed")


def release_fetcher(manifest_url: str, token: str, scratch: Path) -> Callable[[str, Path], None]:
    origin = url_origin(manifest_url)
    github_release = _GITHUB_DOWNLOAD.fullmatch(urllib.parse.urlsplit(manifest_url).path)
    asset_ids: dict[str, int] = {}
    api_url = ""
    if token and origin == ("https", "github.com", 443) and github_release:
        repository, tag, _ = github_release.groups()
        api_url = f"https://api.github.com/repos/{repository}/releases"
        metadata = scratch / "github-release.json"
        fetch(f"{api_url}/tags/{tag}", metadata, token, accept="application/vnd.github+json")
        release = json.loads(metadata.read_bytes())
        if not isinstance(release, dict) or not isinstance(release.get("assets"), list):
            raise InvalidRelease("Invalid GitHub release response")
        for asset in release["assets"]:
            if isinstance(asset, dict) and isinstance(asset.get("name"), str) and type(asset.get("id")) is int:
                asset_ids[asset["name"]] = asset["id"]

    def fetch_release_file(url: str, destination: Path) -> None:
        same_origin = url_origin(url) == origin
        match = _GITHUB_DOWNLOAD.fullmatch(urllib.parse.urlsplit(url).path) if same_origin else None
        if api_url and match and github_release and match.groups()[:2] == github_release.groups()[:2]:
            name = urllib.parse.unquote(match[3])
            if name not in asset_ids:
                raise InvalidRelease("GitHub release asset is unavailable")
            fetch(f"{api_url}/assets/{asset_ids[name]}", destination, token, accept="application/octet-stream")
        else:
            fetch(url, destination, token if same_origin else "")

    return fetch_release_file


def extract_bundle(bundle: Path, destination: Path) -> None:
    with zipfile.ZipFile(bundle) as archive:
        names = set()
        for member in archive.infolist():
            name = member.orig_filename.removesuffix("/") if member.is_dir() else member.orig_filename
            parts = name.split("/")
            file_type = stat.S_IFMT(member.external_attr >> 16)
            if (
                any(part in ("", ".", "..") for part in parts)
                or re.search(r"[\\:\x00-\x1f\x7f]", name)
                or file_type not in (0, stat.S_IFDIR if member.is_dir() else stat.S_IFREG)
                or name in names
            ):
                raise InvalidRelease("Unsafe ZIP member")
            names.add(name)

        destination.mkdir()
        for member in archive.infolist():
            path = destination.joinpath(*member.filename.split("/"))
            if member.is_dir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, path.open("xb") as target:
                    shutil.copyfileobj(source, target)


def release_link(link: Path, releases: Path) -> Path | None:
    if not link.is_symlink():
        return None
    try:
        target = link.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if target.parent == releases and safe_token(target.name) and target.is_dir():
        return target
    return None


def replace_link(path: Path, target: Path) -> None:
    temporary = path.with_name(f".{path.name}.next")
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(target, target_is_directory=True)
    temporary.replace(path)


def remove_release(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def link_or_copy(source: str, destination: str) -> None:
    try:
        os.link(source, destination)
    except OSError as error:
        if error.errno not in (errno.EXDEV, errno.EMLINK):
            raise
        shutil.copy2(source, destination)


def prepare_module(
    name: str,
    module: dict,
    active: Path | None,
    installed_modules: dict,
    destination: Path,
    scratch: Path,
    manifest_url: str,
    fetch_release: Callable[[str, Path], None],
) -> None:
    if (
        active is not None
        and installed_modules.get(name, {}).get("sha256") == module["sha256"]
        and (active / name).is_dir()
        and not (active / name).is_symlink()
    ):
        shutil.copytree(active / name, destination, copy_function=link_or_copy, symlinks=True)
        return

    url = urllib.parse.urljoin(manifest_url, module.get("url") or module["bundle"])
    bundle = scratch / "module.zip"
    fetch_release(url, bundle)
    with bundle.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != module["sha256"]:
            raise InvalidRelease(f"SHA-256 mismatch for {name}")
    extract_bundle(bundle, destination)


def prune_releases(releases: Path, retained: tuple[Path | None, ...]) -> None:
    for entry in releases.iterdir():
        if entry not in retained and (safe_token(entry.name) or entry.name.startswith(".stage-")):
            remove_release(entry)


def link_history(directory: Path, active: Path | None, previous: Path | None) -> None:
    for position, target in enumerate((active, previous), start=1):
        link = directory / f".previous-{position}"
        if target:
            replace_link(link, Path("..") / target.name)
        else:
            link.unlink(missing_ok=True)


def signal_release(restart_token: Path, revision: str) -> None:
    # Config and asset updates each preserve the other line of the token.
    with (restart_token.parent / ".config-watcher.lock").open("a") as config_lock:
        fcntl.flock(config_lock, fcntl.LOCK_EX)
        try:
            token_lines = restart_token.read_text().split("\n", 2)
        except FileNotFoundError:
            token_lines = [""]
        asset_revision = f"assets-revision={revision}"
        if len(token_lines) >= 2 and token_lines[1] == asset_revision:
            return
        config_checksum = token_lines[0] if _SHA256.fullmatch(token_lines[0]) else ""

        with tempfile.NamedTemporaryFile(dir=restart_token.parent, prefix=".assets-restart-", delete=False) as staged:
            token_file = Path(staged.name)
        try:
            token_file.write_text(f"{config_checksum}\n{asset_revision}\n")
            token_file.chmod(0o644)
            token_file.replace(restart_token)
        finally:
            token_file.unlink(missing_ok=True)


def poll(root: Path, manifest_url: str, token: str, restart_token: Path) -> None:
    releases = root / "releases"
    current = root / "current"
    active = release_link(current, releases)
    installed: dict = {}
    if active is not None:
        try:
            installed = parse_manifest(active / "manifest.json")
        except (OSError, ValueError):
            log("Installed manifest could not be read")
        else:
            # A prior process may have exited after swapping current.
            if installed["revision"] == active.name:
                signal_release(restart_token, active.name)

    with tempfile.TemporaryDirectory(prefix=".stage-", dir=releases) as temporary:
        scratch = Path(temporary)
        manifest_file = scratch / "manifest.json"
        fetch_release = release_fetcher(manifest_url, token, scratch)
        fetch_release(manifest_url, manifest_file)
        manifest = parse_manifest(manifest_file)
        revision = manifest["revision"]
        if revision == installed.get("revision"):
            return

        previous = release_link(active / ".previous-1", releases) if active else None
        release = releases / revision
        if release == active:
            raise InvalidRelease("Release revision conflicts with current directory")
        if release == previous:
            if parse_manifest(release / "manifest.json") != manifest:
                raise InvalidRelease("Release revision conflicts with retained history")
            # Keep the retained tree accessible during rollback.
            previous = release_link(active / ".previous-2", releases) if active else None
            link_history(release, active, previous)
        else:
            stage = scratch / "release"
            stage.mkdir()
            for name, module in manifest["modules"].items():
                prepare_module(
                    name,
                    module,
                    active,
                    installed.get("modules", {}),
                    stage / name,
                    scratch,
                    manifest_url,
                    fetch_release,
                )
            shutil.copyfile(manifest_file, stage / "manifest.json")
            if release.exists() or release.is_symlink():
                remove_release(release)
            link_history(stage, active, previous)
            stage.rename(release)

        replace_link(current, Path("releases") / revision)
        signal_release(restart_token, revision)
        log(f"Published {revision}")
    prune_releases(releases, (release, active, previous))


def trigger_signature(path: Path) -> tuple[int, int, bytes] | None:
    try:
        with path.open("rb") as source:
            info = os.fstat(source.fileno())
            return info.st_ino, info.st_mtime_ns, hashlib.file_digest(source, "sha256").digest()
    except OSError:
        return None


def main() -> None:
    def stop(_signum: int, _frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    manifest_url = os.environ.get("STATIC_ASSETS_MANIFEST_URL", "")
    if not manifest_url:
        log("STATIC_ASSETS_MANIFEST_URL is empty. Waiting idle.")
        while True:
            signal.pause()

    interval = os.environ.get("STATIC_ASSETS_POLL_INTERVAL") or "60"
    token = os.environ.get("STATIC_ASSETS_TOKEN", "")
    if not re.fullmatch(r"[1-9][0-9]{0,8}", interval) or "\r" in token or "\n" in token:
        raise SystemExit("[assets-watcher] Set a positive poll interval and a single-line token.")

    trigger = Path(os.environ.get("STATIC_ASSETS_SYNC_TRIGGER") or "/runtime/assets-sync.trigger")
    restart_token = Path(os.environ.get("RESTART_TOKEN_PATH") or "/runtime/restart.token")
    root = Path(os.environ.get("ASSETS_ROOT") or "/srv/game-assets").resolve()
    (root / "releases").mkdir(parents=True, exist_ok=True)
    with (root / ".assets-watcher.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("[assets-watcher] Another watcher holds the release volume lock.") from None

        seen_trigger = trigger_signature(trigger)
        next_poll = 0.0
        while True:
            changed_trigger = trigger_signature(trigger)
            now = time.monotonic()
            if changed_trigger != seen_trigger or now >= next_poll:
                seen_trigger = changed_trigger
                try:
                    poll(root, manifest_url, token, restart_token)
                except (OSError, ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as error:
                    reason = str(error) if isinstance(error, InvalidRelease) else type(error).__name__
                    log(f"Sync failed and will retry ({reason})")
                next_poll = time.monotonic() + int(interval)
            time.sleep(max(0, min(1, next_poll - time.monotonic())))


if __name__ == "__main__":
    main()
