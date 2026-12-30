#!/usr/bin/env python3
"""Validate deployment inputs and install verified releases with the server fetcher."""

import argparse
import contextlib
import fcntl
import json
import os
import pathlib
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import tomllib
import unicodedata
import uuid

CONFIG = pathlib.Path("/config/config.toml")
KEYS = pathlib.Path("/keys")
DEFAULT_KEY = pathlib.Path("/app/default_server_key.pem")
RUNTIME = pathlib.Path("/runtime")
CACHE = pathlib.Path("/srv/release-cache")
DEFAULT_REPOS = {
    "BASE_ASSETS": "Ayupyon/NPPS4-base-assets",
    "WEB": "Ayupyon/NPPS4-web-management-frontend",
}
TREES = (
    ("BASE_ASSETS", "resources", "base-assets"),
    ("WEB", "web", "web"),
)
RESOURCE_MODULES = ("units", "items", "songs", "events", "previews")
RESOURCE_DATABASES = (
    "units/unit.db_",
    "units/unit_catalog.sqlite",
    "items/item.db_",
    "songs/live.db_",
    "events/event_catalog.sqlite",
)
EXPECTED = {
    "base_dir": "/srv/release-cache/base-assets/current",
    "overlay_db": "/app/data/overlays.sqlite",
    "compiled_dir": "/runtime/compiled",
    "restart_token_file": "/runtime/restart.token",
    "npps4_health_url": "http://127.0.0.1:51378/event-health",
    "public_asset_base_url": "/game-assets",
}
VERSION_PATTERN = r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
VERSION = re.compile(VERSION_PATTERN)
RESOURCE_VERSION = re.compile(VERSION_PATTERN + r"-resources")
SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def parse_bool_env(environment, name, default=True):
    raw = environment.get(name, "")
    if raw is None or raw.strip() == "":
        return default
    normalized = raw.strip().lower()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise ValueError(f"{name} must be true or false")


def _safe_relative_path(name):
    if (
        not isinstance(name, str)
        or not name
        or "\\" in name
        or name.startswith("/")
        or any(part in ("", ".", "..") for part in name.split("/"))
        or re.match(r"^[A-Za-z]:", name)
        or any(unicodedata.category(ch) == "Cc" for ch in name)
    ):
        raise ValueError(f"Unsafe relative path in manifest: {name!r}")
    return name


def _check_regular_dir(path, label):
    if path.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {path}")
    if path.exists() and not path.is_dir():
        raise ValueError(f"{label} must be a directory: {path}")


def _check_no_symlinks(root):
    def fail(error):
        raise error

    for directory, names, filenames in os.walk(root, followlinks=False, onerror=fail):
        parent = pathlib.Path(directory)
        if parent.is_symlink():
            raise ValueError(f"Symlink inside installed release: {parent}")
        for name in (*names, *filenames):
            entry = parent / name
            if entry.is_symlink():
                raise ValueError(f"Symlink inside installed release: {entry}")


def validate_installed_release(tree_dir, kind, tag):
    _check_regular_dir(tree_dir, f"Release tree ({tree_dir.name})")
    releases_dir = tree_dir / "releases"
    _check_regular_dir(releases_dir, f"Releases directory ({tree_dir.name})")
    release_dir = releases_dir / tag
    if not release_dir.exists() and not release_dir.is_symlink():
        return None
    if release_dir.is_symlink() or not release_dir.is_dir():
        raise ValueError(f"Installed release must be a directory (not a symlink): {release_dir}")
    releases_root = releases_dir.resolve(strict=True)
    resolved_release = release_dir.resolve(strict=True)
    if resolved_release.parent != releases_root:
        raise ValueError(f"Installed release escapes releases directory: {release_dir}")
    _check_no_symlinks(resolved_release)

    if kind == "resources":
        manifest_path = resolved_release / "manifest.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ValueError(f"Installed resource release {tag} is missing manifest.json")
        try:
            manifest = json.loads(manifest_path.read_bytes())
        except (ValueError, UnicodeDecodeError) as error:
            raise ValueError(f"Installed resource release {tag} has invalid manifest.json: {error}") from error
        if not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int:
            raise ValueError(f"Installed resource release {tag} has invalid manifest.json schema")
        if manifest["schema_version"] != 2 or manifest.get("release_tag") != tag:
            raise ValueError(f"Installed resource release {tag} manifest schema or release_tag mismatch")
        modules = manifest.get("modules")
        if not isinstance(modules, dict) or not all(isinstance(modules.get(name), dict) for name in RESOURCE_MODULES):
            raise ValueError(f"Installed resource release {tag} manifest is missing required modules")
        shards = modules["previews"].get("shards")
        if not isinstance(shards, list):
            raise ValueError(f"Installed resource release {tag} manifest has invalid preview shards")

        previews_dir = resolved_release / "previews"
        previews_manifest_path = previews_dir / "manifest.json"
        if previews_manifest_path.is_symlink() or not previews_manifest_path.is_file():
            raise ValueError(f"Installed resource release {tag} is missing previews/manifest.json")
        try:
            previews_manifest = json.loads(previews_manifest_path.read_bytes())
        except (ValueError, UnicodeDecodeError) as error:
            raise ValueError(f"Installed resource release {tag} has invalid previews/manifest.json: {error}") from error
        if not isinstance(previews_manifest, dict) or previews_manifest.get("shards") != shards:
            raise ValueError(f"Installed resource release {tag} preview shard manifest mismatch")

        previews_root = previews_dir.resolve(strict=True)
        for shard in shards:
            if not isinstance(shard, dict) or not isinstance(shard.get("files"), list):
                raise ValueError(f"Installed resource release {tag} has invalid preview shard entry")
            for relative in shard["files"]:
                safe = _safe_relative_path(relative)
                preview_file = previews_root / safe
                if preview_file.is_symlink() or not preview_file.is_file():
                    raise ValueError(f"Installed resource release {tag} is missing preview file: {safe}")
                if not preview_file.resolve(strict=True).is_relative_to(previews_root):
                    raise ValueError(f"Installed resource release {tag} preview file escapes previews directory: {safe}")

        for filename in RESOURCE_DATABASES:
            db_path = resolved_release / filename
            if db_path.is_symlink() or not db_path.is_file():
                raise ValueError(f"Installed resource release {tag} is missing SQLite database: {filename}")
            try:
                with db_path.open("rb") as stream:
                    if stream.read(16) != b"SQLite format 3\0":
                        raise ValueError(f"Installed resource release {tag} has invalid SQLite header: {filename}")
                with contextlib.closing(sqlite3.connect(f"{db_path.resolve(strict=True).as_uri()}?mode=ro", uri=True)) as db:
                    result = db.execute("PRAGMA quick_check").fetchall()
                if result != [("ok",)]:
                    raise ValueError(f"Installed resource release {tag} SQLite quick_check failed: {filename}")
            except sqlite3.Error as error:
                raise ValueError(f"Installed resource release {tag} SQLite quick_check failed: {filename}: {error}") from error
    elif kind == "web":
        index_path = resolved_release / "index.html"
        if index_path.is_symlink() or not index_path.is_file():
            raise ValueError(f"Installed web release {tag} is missing index.html")
    else:
        raise ValueError(f"Unsupported release kind: {kind}")

    return resolved_release


def _restore_pointer(tree_dir, name, target):
    pointer = tree_dir / name
    if target is None:
        pointer.unlink(missing_ok=True)
        return
    temporary = tree_dir / f".pointer-{uuid.uuid4().hex}"
    try:
        temporary.symlink_to(target, target_is_directory=True)
        os.replace(temporary, pointer)
    finally:
        temporary.unlink(missing_ok=True)


def activate_installed_release(tree_dir, release_dir):
    _check_regular_dir(tree_dir, f"Release tree ({tree_dir.name})")
    releases_dir = tree_dir / "releases"
    _check_regular_dir(releases_dir, f"Releases directory ({tree_dir.name})")
    with locked(tree_dir / ".fetch.lock"):
        releases_root = releases_dir.resolve(strict=True)
        target_dir = release_dir.resolve(strict=True)
        if target_dir.parent != releases_root or not target_dir.is_dir():
            raise ValueError(f"Installed release is outside releases directory: {release_dir}")

        current = tree_dir / "current"
        previous = tree_dir / ".previous-1"
        old_current = None
        old_current_resolved = None
        if current.is_symlink():
            try:
                old_current_resolved = current.resolve(strict=True)
            except FileNotFoundError:
                raise ValueError(f"Release pointer is broken: {current}") from None
            if old_current_resolved.parent != releases_root or not old_current_resolved.is_dir():
                raise ValueError(f"Release pointer is outside releases: {current}")
            if old_current_resolved == target_dir:
                return
            old_current = os.readlink(current)
        elif current.exists():
            raise ValueError(f"Release pointer is not a symlink: {current}")

        old_previous = None
        if previous.is_symlink():
            old_previous = os.readlink(previous)
        elif previous.exists():
            raise ValueError(f"Release pointer is not a symlink: {previous}")

        current_temp = tree_dir / f".pointer-{uuid.uuid4().hex}"
        previous_temp = tree_dir / f".pointer-{uuid.uuid4().hex}" if old_current_resolved is not None else None
        current_changed = False
        previous_changed = False
        try:
            current_temp.symlink_to(pathlib.Path("releases") / target_dir.name, target_is_directory=True)
            if previous_temp is not None:
                previous_temp.symlink_to(pathlib.Path("releases") / old_current_resolved.name, target_is_directory=True)
                os.replace(previous_temp, previous)
                previous_changed = True
            os.replace(current_temp, current)
            current_changed = True
        except BaseException:
            if current_changed:
                _restore_pointer(tree_dir, "current", old_current)
            if previous_changed:
                _restore_pointer(tree_dir, ".previous-1", old_previous)
            raise
        finally:
            current_temp.unlink(missing_ok=True)
            if previous_temp is not None:
                previous_temp.unlink(missing_ok=True)


def validate_selection(environment, cache=None):
    cache_root = CACHE if cache is None else cache
    image = environment.get("SERVER_IMAGE", "")
    image_name, separator, image_tag = image.rpartition(":")
    if not separator or not image_name or not VERSION.fullmatch(image_tag):
        raise ValueError("SERVER_IMAGE must specify an exact vX.Y.Z image tag")
    if not RESOURCE_VERSION.fullmatch(environment.get("BASE_ASSETS_TAG", "")):
        raise ValueError("BASE_ASSETS_TAG must be an exact vX.Y.Z-resources tag")
    if not VERSION.fullmatch(environment.get("WEB_TAG", "")):
        raise ValueError("WEB_TAG must be an exact vX.Y.Z tag")
    allow_online = parse_bool_env(environment, "ALLOW_ONLINE_INSTALL", default=True)
    offline_root = cache_root / "offline"
    _check_regular_dir(offline_root, "Offline directory")

    sources = {}
    for prefix, kind, tree_name in TREES:
        tag = environment[prefix + "_TAG"]
        installed = validate_installed_release(cache_root / tree_name, kind, tag)
        if installed is not None:
            sources[prefix] = ("installed", str(installed))
            continue

        offline_dir = offline_root / tree_name
        _check_regular_dir(offline_dir, f"Offline directory for {tree_name}")
        if offline_dir.is_dir() and any(offline_dir.iterdir()):
            sources[prefix] = ("--from-dir", str(offline_dir))
            continue

        if not allow_online:
            raise ValueError(
                f"Release {tag} for {tree_name} is not installed at {cache_root / tree_name / 'releases' / tag} "
                f"and no offline bundle was found at {offline_dir}; "
                "provide the offline bundle or set ALLOW_ONLINE_INSTALL=true"
            )

        repo = environment.get(prefix + "_REPO", "").strip() or DEFAULT_REPOS[prefix]
        if not SLUG.fullmatch(repo) or any(part in (".", "..") for part in repo.split("/")):
            raise ValueError(f"{prefix}_REPO must be a repository slug when online install is enabled")
        sources[prefix] = ("--repo", repo)
    return sources


def validate_local_config(path=CONFIG, keys=KEYS, default_key=DEFAULT_KEY):
    with path.open("rb") as source:
        config = tomllib.load(source)
    main = config.get("main", {})
    if not isinstance(main, dict):
        raise ValueError("[main] must be a table")
    names = [name for name in ("server_private_key", "pkey") if name in main]
    if len(names) != 1 or not isinstance(main[names[0]], str):
        raise ValueError("Set one explicit [main] server_private_key inside /keys")
    key_path = pathlib.Path(main[names[0]])
    if not key_path.is_absolute():
        raise ValueError("The configured private key must be an absolute path inside /keys")
    key_root = keys.resolve(strict=True)
    resolved = key_path.resolve(strict=True)
    if not resolved.is_relative_to(key_root) or resolved == key_root or not resolved.is_file():
        raise ValueError("The configured private key must resolve to a file inside /keys")
    assets = config.get("static_assets", {})
    if not isinstance(assets, dict):
        raise ValueError("[static_assets] must be a table")
    for name, expected in EXPECTED.items():
        if assets.get(name) != expected:
            raise ValueError(f"[static_assets] {name} must be {expected}")

    # Compare public components too: a renamed or re-encoded bundled key is unsafe.
    from Cryptodome.PublicKey import RSA

    password = os.environ.get("NPPS_KEY_PASSWORD") or main.get("server_private_key_password", main.get("pkeypass", "")) or None
    configured = RSA.import_key(resolved.read_bytes(), passphrase=password)
    default = RSA.import_key(default_key.read_bytes())
    if not configured.has_private() or (configured.n, configured.e) == (default.n, default.e):
        raise ValueError("The configured key must be a private key distinct from the bundled default")
    subprocess.run([sys.executable, "-m", "npps4.static_assets.fetch", "--validate-config", str(path)], check=True)


@contextlib.contextmanager
def locked(path, *, shared=False, nonblocking=False):
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"Lock is not a regular file: {path}")
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        if nonblocking:
            mode |= fcntl.LOCK_NB
        fcntl.flock(descriptor, mode)
        yield
    finally:
        os.close(descriptor)


def update_token(*, reload_config=False):
    compiled = RUNTIME / "compiled"
    if compiled.is_symlink():
        raise ValueError("Compiled directory must not be a symlink")
    compiled.mkdir(parents=True, exist_ok=True)
    token = RUNTIME / "restart.token"
    with locked(compiled / ".apply.lock"):
        if token.is_symlink():
            raise ValueError("Restart token must not be a symlink")
        if token.exists():
            lines = token.read_text(encoding="utf-8").splitlines()
            if not lines or not lines[0] or (len(lines) > 1 and not lines[1].startswith("assets-revision=")):
                raise ValueError("Invalid restart token")
        else:
            lines = ["config=" + uuid.uuid4().hex]
        if len(lines) == 1:
            lines.append("assets-revision=")
        if reload_config:
            lines[0] = "config=" + uuid.uuid4().hex
        descriptor, temporary_name = tempfile.mkstemp(prefix=".restart-", dir=RUNTIME)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
                output.write("\n".join(lines) + "\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary_name, token)
        finally:
            pathlib.Path(temporary_name).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--validate-only", action="store_true")
    mode.add_argument("--validate-config-only", action="store_true")
    mode.add_argument("--reload", action="store_true")
    args = parser.parse_args()
    try:
        if not os.environ.get("NPPS_KEY_PASSWORD"):
            os.environ.pop("NPPS_KEY_PASSWORD", None)
        sources = {} if args.reload or args.validate_config_only else validate_selection(os.environ)
        validate_local_config()
        if args.validate_only or args.validate_config_only:
            return 0
        RUNTIME.mkdir(parents=True, exist_ok=True)
        if args.reload:
            update_token(reload_config=True)
            return 0
        # The game holds a shared lock for its entire lifetime. Refuse to alter
        # either active cache while any existing consumer can be using it.
        with locked(RUNTIME / "deployment.lock", nonblocking=True):
            marker = RUNTIME / "release-in-progress"
            if marker.is_symlink():
                raise ValueError("Release marker must not be a symlink")
            marker.write_text("Initialization incomplete\n", encoding="utf-8")
            for prefix, kind, destination in TREES:
                option, source = sources[prefix]
                if option == "installed":
                    activate_installed_release(CACHE / destination, pathlib.Path(source))
                else:
                    subprocess.run(
                        [
                            sys.executable, "-m", "npps4.static_assets.fetch", kind,
                            "--tag", os.environ[prefix + "_TAG"],
                            "--dest", str(CACHE / destination),
                            "--keep", "2", option, source,
                        ],
                        check=True,
                    )
            update_token()
            marker.unlink()
        print("Both releases are verified and ready.")
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, tomllib.TOMLDecodeError) as error:
        print(f"assets-init: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
