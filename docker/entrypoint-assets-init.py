#!/usr/bin/env python3
"""Validate deployment inputs and install verified releases with the server fetcher."""

import argparse
import contextlib
import fcntl
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import tomllib
import uuid

CONFIG = pathlib.Path("/config/config.toml")
KEYS = pathlib.Path("/keys")
DEFAULT_KEY = pathlib.Path("/app/default_server_key.pem")
RUNTIME = pathlib.Path("/runtime")
CACHE = pathlib.Path("/srv/release-cache")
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


def validate_selection(environment):
    image = environment.get("SERVER_IMAGE", "")
    image_name, separator, image_tag = image.rpartition(":")
    if not separator or not image_name or not VERSION.fullmatch(image_tag):
        raise ValueError("SERVER_IMAGE must specify an exact vX.Y.Z image tag")
    if not RESOURCE_VERSION.fullmatch(environment.get("BASE_ASSETS_TAG", "")):
        raise ValueError("BASE_ASSETS_TAG must be an exact vX.Y.Z-resources tag")
    if not VERSION.fullmatch(environment.get("WEB_TAG", "")):
        raise ValueError("WEB_TAG must be an exact vX.Y.Z tag")
    sources = {}
    for prefix in ("BASE_ASSETS", "WEB"):
        source = environment.get(prefix + "_FROM_DIR", "")
        if source:
            path = pathlib.Path(source)
            if not path.is_absolute() or path.is_symlink() or not path.exists():
                raise ValueError(f"{prefix}_FROM_DIR must be an existing absolute container path")
            if prefix == "BASE_ASSETS" and not path.is_dir():
                raise ValueError("BASE_ASSETS_FROM_DIR must be a directory")
            if prefix == "WEB" and not (path.is_dir() or (path.is_file() and path.suffix.lower() == ".zip")):
                raise ValueError("WEB_FROM_DIR must be a directory or ZIP")
            sources[prefix] = ("--from-dir", source)
        else:
            repo = environment.get(prefix + "_REPO", "")
            if not SLUG.fullmatch(repo) or any(part in (".", "..") for part in repo.split("/")):
                raise ValueError(f"{prefix}_REPO must be a repository slug when offline input is not set")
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
            for prefix, kind, destination in (
                ("BASE_ASSETS", "resources", "base-assets"),
                ("WEB", "web", "web"),
            ):
                option, source = sources[prefix]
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
