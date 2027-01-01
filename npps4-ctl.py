#!/usr/bin/env python3
"""Cross-platform controller for NPPS4 host assets and Docker Compose services."""

import argparse
import collections
import collections.abc
import contextlib
import datetime
import hashlib
import http.client
import io
import json
import os
import pathlib
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import zlib

DEPLOY_DIR = pathlib.Path(__file__).resolve().parent
DEFAULT_REPOS = {
    "resources": "Ayupyon/NPPS4-base-assets",
    "admin-web": "Ayupyon/NPPS4-web-management-frontend",
}
ENV_REPO_KEYS = {
    "resources": "BASE_ASSETS_REPO",
    "admin-web": "WEB_REPO",
}
TARGETS = ("resources", "admin-web")
CORE_RESOURCE_MODULES = ("units", "items", "songs", "events")
ALL_RESOURCE_MODULES = ("units", "items", "songs", "events", "previews")
RESOURCE_DATABASES = (
    "units/unit.db_",
    "units/unit_catalog.sqlite",
    "items/item.db_",
    "songs/live.db_",
    "events/event_catalog.sqlite",
)
EXPECTED_STATIC_ASSETS = {
    "base_dir": "/srv/resources",
    "overlay_db": "/app/data/overlays.sqlite",
    "compiled_dir": "/runtime/compiled",
    "npps4_health_url": "http://npps4:51376/event-health",
    "public_asset_base_url": "/game-assets",
}
SUDO_PRESERVE_ENV = (
    "SERVER_IMAGE",
    "ACTIVE_RESOURCES_DIR",
    "ACTIVE_ADMIN_WEB_DIR",
    "NPPS_KEY_PASSWORD",
    "CADDY_BIND_HOST",
    "CADDY_HOST_PORT",
    "CADDY_PORT",
    "CADDY_TUNNEL_PORT",
    "ADMIN_API_PORT",
    "NPPS4_WORKER",
    "NPPS4_STOP_GRACE_PERIOD",
    "TUNNEL_READY_TIMEOUT",
    "CLOUDFLARED_PROTOCOL",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)
SERVICES = ("npps4", "admin-api", "caddy", "tunnel")
VERSION_CORE = r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
VERSION_RE = re.compile(VERSION_CORE + r"\Z")
RESOURCES_TAG_RE = re.compile(VERSION_CORE + r"-resources\Z")
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
IMAGE_PATH_RE = re.compile(r"images/([0-9a-f]{2})/([0-9a-f]{64})\.webp\Z")
SHARD_NAME_RE = re.compile(r"previews-shard-[0-9]{3}\.zip\Z")
SLUG_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com\Z")
LOADED_IMAGE_RE = re.compile(r"Loaded image:\s+(\S+)\Z")
LOADED_IMAGE_ID_RE = re.compile(r"Loaded image ID:\s+(sha256:[0-9a-f]{64})\Z")
ARCHIVE_SUFFIXES = (".tar", ".tar.gz", ".tgz")
STREAM_CHUNK_SIZE = 1024 * 1024
DOWNLOAD_CHUNK_SIZE = 64 * 1024
PROGRESS_INTERVAL_SECONDS = 0.1
SPEED_WINDOW_SECONDS = 2.0
WAIT_TIMEOUT_SECONDS = "180"


class ControlError(RuntimeError):
    """Raised when validation, asset installation, or Docker control fails."""


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_relative_path(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name
        or "\\" in name
        or name.startswith("/")
        or any(part in ("", ".", "..") for part in name.split("/"))
        or re.match(r"^[A-Za-z]:", name)
        or any(unicodedata.category(ch) == "Cc" for ch in name)
    ):
        raise ControlError(f"Unsafe relative path: {name!r}")
    return name


def _safe_asset_name(name: str) -> str:
    _safe_relative_path(name)
    if "/" in name:
        raise ControlError(f"Unsafe asset filename: {name!r}")
    return name


def _sha256_file(path: pathlib.Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    if path.is_symlink():
        raise ControlError(f"Refusing to overwrite symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent,
        prefix=".tmp-",
        mode="w",
        encoding="utf-8",
        newline="\n",
        delete=False,
    ) as stream:
        temporary = pathlib.Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: pathlib.Path, payload: dict) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _ensure_tree_dir(root: pathlib.Path) -> pathlib.Path:
    if root.is_symlink():
        raise ControlError(f"Resource root must not be a symlink: {root}")
    root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise ControlError(f"Resource root is not a directory: {root}")
    gitignore = root / ".gitignore"
    if gitignore.is_symlink():
        raise ControlError(f"Resource .gitignore must not be a symlink: {gitignore}")
    if not gitignore.exists():
        _atomic_write_text(gitignore, "*\n")
    return root


def _check_no_symlinks(root: pathlib.Path) -> None:
    def fail(error: OSError) -> None:
        raise error

    for directory, names, filenames in os.walk(root, followlinks=False, onerror=fail):
        parent = pathlib.Path(directory)
        if parent.is_symlink():
            raise ControlError(f"Symlink inside asset directory: {parent}")
        for name in (*names, *filenames):
            entry = parent / name
            if entry.is_symlink():
                raise ControlError(f"Symlink inside asset directory: {entry}")


def _check_sqlite_databases(root: pathlib.Path) -> None:
    for relative in RESOURCE_DATABASES:
        db_path = root / relative
        if db_path.is_symlink() or not db_path.is_file():
            raise ControlError(f"Missing SQLite database: {relative}")
        try:
            with db_path.open("rb") as stream:
                if stream.read(16) != b"SQLite format 3\0":
                    raise ControlError(f"Invalid SQLite database header: {relative}")
            resolved = db_path.resolve(strict=True)
            with contextlib.closing(sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)) as db:
                result = db.execute("PRAGMA quick_check").fetchall()
            if result != [("ok",)]:
                raise ControlError(f"SQLite quick_check failed: {relative}")
        except sqlite3.Error as error:
            raise ControlError(f"SQLite quick_check failed for {relative}: {error}") from error


def _read_json_object(path: pathlib.Path, label: str) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ControlError(f"Missing {label}: {path}")
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, UnicodeDecodeError) as error:
        raise ControlError(f"Invalid {label} at {path}: {error}") from error
    if not isinstance(data, dict):
        raise ControlError(f"{label} must be a JSON object: {path}")
    return data


def _read_checksums(path: pathlib.Path) -> dict[str, str]:
    if path.is_symlink() or not path.is_file():
        raise ControlError(f"Missing SHA256SUMS: {path}")
    checksums: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
        if not match:
            raise ControlError(f"Invalid SHA256SUMS entry: {line!r}")
        name = _safe_asset_name(match.group(2))
        if name in checksums:
            raise ControlError(f"Duplicate SHA256SUMS entry: {name}")
        checksums[name] = match.group(1).lower()
    if not checksums:
        raise ControlError("SHA256SUMS is empty")
    return checksums


def _parse_env_file(path: pathlib.Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    if path.is_symlink() or not path.is_file():
        raise ControlError(f".env must be a regular file: {path}")
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ControlError(f"Invalid .env line {lineno}: missing '='")
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ControlError(f"Invalid .env key on line {lineno}: {key!r}")
        raw_value = raw_value.strip()
        if len(raw_value) >= 2 and raw_value[0] == raw_value[-1] and raw_value[0] in ("'", '"'):
            quote = raw_value[0]
            value = raw_value[1:-1]
            if quote == '"':
                value = value.replace('\\"', '"').replace("\\\\", "\\")
        else:
            value = raw_value
        values[key] = value
    return values


def load_effective_env(deploy_dir: pathlib.Path, *, require_env_file: bool) -> dict[str, str]:
    env_path = deploy_dir / ".env"
    if require_env_file and (env_path.is_symlink() or not env_path.is_file()):
        raise ControlError("Create .env from .env.example before starting services.")
    merged = _parse_env_file(env_path)
    merged.update(os.environ)
    return merged


def _normalize_version_spec(target: str, raw_version: str) -> tuple[str, str]:
    """Return (local_dir_name, release_tag) for a formal version argument."""
    value = raw_version.strip()
    if target == "resources":
        if RESOURCES_TAG_RE.fullmatch(value):
            return value.removesuffix("-resources"), value
        if VERSION_RE.fullmatch(value):
            return value, f"{value}-resources"
        raise ControlError(f"Invalid resources version {raw_version!r}; expected vX.Y.Z or vX.Y.Z-resources")
    if target == "admin-web":
        if VERSION_RE.fullmatch(value):
            return value, value
        raise ControlError(f"Invalid admin-web version {raw_version!r}; expected vX.Y.Z")
    raise ControlError(f"Unsupported asset target: {target}")


def _validate_target_selector(target: str, name: str) -> tuple[str, str | None]:
    """Validate an `assets use` selector and return (dir_name, expected_release_tag)."""
    if name == "staging":
        return "staging", None
    if VERSION_RE.fullmatch(name):
        return name, f"{name}-resources" if target == "resources" else name
    raise ControlError(f"Invalid version selector {name!r}; expected vX.Y.Z or staging")


def _validate_repo_slug(slug: str, label: str) -> str:
    if not SLUG_RE.fullmatch(slug) or any(part in (".", "..") for part in slug.split("/")):
        raise ControlError(f"Invalid {label} repository slug: {slug!r}")
    return slug


def _read_current_descriptor(tree_dir: pathlib.Path, target: str) -> dict:
    descriptor_path = tree_dir / "current.json"
    data = _read_json_object(descriptor_path, f"{target}/current.json")
    active = data.get("active")
    if not isinstance(active, str) or (active != "staging" and not VERSION_RE.fullmatch(active)):
        raise ControlError(f"Invalid active field in {target}/current.json: {active!r}")
    release_tag = data.get("release_tag")
    if active == "staging":
        if release_tag is not None:
            raise ControlError(f"{target}/current.json release_tag must be null when active is staging")
    else:
        expected_tag = f"{active}-resources" if target == "resources" else active
        if release_tag != expected_tag:
            raise ControlError(
                f"{target}/current.json release_tag {release_tag!r} does not match active {active!r}"
            )
    source = data.get("source")
    if active == "staging":
        if source != "staging":
            raise ControlError(f"{target}/current.json source must be 'staging' when active is staging")
    elif source not in ("github", "offline", "staging"):
        raise ControlError(f"Invalid source in {target}/current.json: {source!r}")
    updated_at = data.get("updated_at")
    if not isinstance(updated_at, str) or not updated_at:
        raise ControlError(f"Invalid updated_at in {target}/current.json")
    return data


def _write_current_descriptor(tree_dir: pathlib.Path, target: str, active: str, source: str) -> dict:
    _ensure_tree_dir(tree_dir)
    if active == "staging":
        release_tag = None
        effective_source = "staging"
    else:
        release_tag = f"{active}-resources" if target == "resources" else active
        effective_source = source
    payload = {
        "active": active,
        "release_tag": release_tag,
        "source": effective_source,
        "updated_at": _utc_now_iso(),
    }
    _atomic_write_json(tree_dir / "current.json", payload)
    return payload


def validate_asset_dir(tree_dir: pathlib.Path, target: str, active: str) -> pathlib.Path:
    """Validate an installed version directory or staging directory."""
    if tree_dir.is_symlink() or not tree_dir.is_dir():
        raise ControlError(f"Missing resource tree directory: {tree_dir}")
    target_dir = tree_dir / active
    if target_dir.is_symlink() or not target_dir.is_dir():
        raise ControlError(f"Missing or unsafe asset directory: {target_dir}")
    root = tree_dir.resolve(strict=True)
    resolved = target_dir.resolve(strict=True)
    if resolved.parent != root:
        raise ControlError(f"Asset directory escapes {tree_dir}: {target_dir}")
    _check_no_symlinks(resolved)

    if target == "admin-web":
        index_path = resolved / "index.html"
        if index_path.is_symlink() or not index_path.is_file() or index_path.stat().st_size == 0:
            raise ControlError(f"{target}/{active} is missing a non-empty index.html")
        return resolved

    if target != "resources":
        raise ControlError(f"Unsupported asset target: {target}")

    if active == "staging":
        for module in CORE_RESOURCE_MODULES:
            module_dir = resolved / module
            if module_dir.is_symlink() or not module_dir.is_dir():
                raise ControlError(f"resources/staging is missing core module directory: {module}")
        manifest_path = resolved / "manifest.json"
        if manifest_path.exists() or manifest_path.is_symlink():
            manifest = _read_json_object(manifest_path, "resources/staging/manifest.json")
            if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 2:
                raise ControlError("resources/staging/manifest.json must have schema_version == 2")
        _check_sqlite_databases(resolved)
        return resolved

    expected_tag = f"{active}-resources"
    manifest = _read_json_object(resolved / "manifest.json", f"resources/{active}/manifest.json")
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 2:
        raise ControlError(f"resources/{active} manifest schema_version must be 2")
    if manifest.get("release_tag") != expected_tag:
        raise ControlError(f"resources/{active} manifest release_tag mismatch: expected {expected_tag}")
    modules = manifest.get("modules")
    if not isinstance(modules, dict) or not all(isinstance(modules.get(name), dict) for name in ALL_RESOURCE_MODULES):
        raise ControlError(f"resources/{active} manifest is missing required modules")
    shards = modules["previews"].get("shards")
    if not isinstance(shards, list):
        raise ControlError(f"resources/{active} manifest has invalid preview shards")
    previews_dir = resolved / "previews"
    previews_manifest = _read_json_object(previews_dir / "manifest.json", f"resources/{active}/previews/manifest.json")
    if previews_manifest.get("shards") != shards:
        raise ControlError(f"resources/{active} previews/manifest.json shards do not match release manifest")
    previews_root = previews_dir.resolve(strict=True)
    for shard in shards:
        if not isinstance(shard, dict) or not isinstance(shard.get("files"), list):
            raise ControlError(f"resources/{active} has invalid preview shard entry")
        for relative in shard["files"]:
            safe = _safe_relative_path(relative)
            preview_file = previews_root / safe
            if preview_file.is_symlink() or not preview_file.is_file():
                raise ControlError(f"resources/{active} is missing preview file: {safe}")
            if not preview_file.resolve(strict=True).is_relative_to(previews_root):
                raise ControlError(f"resources/{active} preview file escapes previews directory: {safe}")
    _check_sqlite_databases(resolved)
    return resolved


def _proxy_bypassed(hostname: str | None, no_proxy: str) -> bool:
    if not hostname or not no_proxy:
        return False
    host = hostname.strip().lower().rstrip(".")
    for raw_entry in no_proxy.split(","):
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if entry.startswith("["):
            end = entry.find("]")
            if end == -1:
                continue
            entry = entry[1:end]
        elif entry.count(":") == 1:
            entry = entry.rsplit(":", 1)[0]
        entry = entry.rstrip(".").lstrip(".")
        if host == entry or host.endswith("." + entry):
            return True
    return False


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Require HTTPS redirects and strip Authorization on cross-host hops."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        target_parts = urllib.parse.urlsplit(resolved)
        if target_parts.scheme.lower() != "https" or not target_parts.hostname:
            raise ControlError(f"Refusing insecure redirect target: {resolved}")
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is None:
            return None
        origin_parts = urllib.parse.urlsplit(req.full_url)
        if target_parts.netloc.lower() != origin_parts.netloc.lower():
            for header_map in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(header_map):
                    if key.lower() == "authorization":
                        del header_map[key]
        return new_req


def _build_url_opener(env: dict[str, str], target_url: str) -> urllib.request.OpenerDirector:
    no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
    parsed = urllib.parse.urlsplit(target_url)
    proxies: dict[str, str] = {}
    if not _proxy_bypassed(parsed.hostname, no_proxy):
        http_proxy = env.get("HTTP_PROXY") or env.get("http_proxy") or ""
        https_proxy = env.get("HTTPS_PROXY") or env.get("https_proxy") or ""
        all_proxy = env.get("ALL_PROXY") or env.get("all_proxy") or ""
        if http_proxy or all_proxy:
            proxies["http"] = http_proxy or all_proxy
        if https_proxy or all_proxy:
            proxies["https"] = https_proxy or all_proxy
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _SafeRedirectHandler())


def _github_headers(env: dict[str, str], accept: str) -> dict[str, str]:
    headers = {
        "Accept": accept,
        "User-Agent": "npps4-ctl/2",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = env.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_get_json(url: str, env: dict[str, str]) -> dict:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() != "api.github.com":
        raise ControlError(f"Refusing non-GitHub API URL: {url}")
    request = urllib.request.Request(url, headers=_github_headers(env, "application/vnd.github+json"))
    opener = _build_url_opener(env, url)
    try:
        with opener.open(request, timeout=60) as response:
            if response.status != 200:
                raise ControlError(f"GitHub API returned HTTP {response.status} for {url}")
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise ControlError(f"GitHub API returned HTTP {error.code} for {url}") from error
    except (OSError, ValueError, UnicodeDecodeError) as error:
        raise ControlError(f"GitHub API request failed for {url}: {error}") from error
    if not isinstance(data, dict):
        raise ControlError(f"GitHub API returned unexpected payload for {url}")
    return data


def _format_bytes(num_bytes: float) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    value = max(0.0, float(num_bytes))
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TiB"


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def _stream_supports_unicode(stream: object) -> bool:
    encoding = getattr(stream, "encoding", None) or sys.getdefaultencoding() or "ascii"
    if encoding.lower().replace("-", "").replace("_", "") == "gb18030":
        return False
    try:
        "█░".encode(encoding)
    except (LookupError, UnicodeEncodeError):
        return False
    return True


def _terminal_columns(stream: object) -> int:
    raw_cols = os.environ.get("COLUMNS", "").strip()
    if raw_cols.isascii() and raw_cols.isdigit():
        parsed = int(raw_cols)
        if parsed > 0:
            return parsed
    fileno = getattr(stream, "fileno", None)
    if callable(fileno):
        try:
            cols = os.get_terminal_size(fileno()).columns
            if cols > 0:
                return cols
        except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
            pass
    cols = shutil.get_terminal_size((80, 24)).columns
    return cols if cols > 0 else 80


def _char_display_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(text: str) -> int:
    return sum(_char_display_width(ch) for ch in text)


def _progress_is_interactive(stream: object, *, show_progress: bool, env: dict[str, str]) -> bool:
    if not show_progress:
        return False
    if env.get("TERM", "").strip().lower() == "dumb":
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(callable(isatty) and isatty())


def _truncate_display(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if _display_width(text) <= max_width:
        return text
    if max_width <= 3:
        out: list[str] = []
        used = 0
        for ch in text:
            ch_w = _char_display_width(ch)
            if used + ch_w > max_width:
                break
            out.append(ch)
            used += ch_w
        return "".join(out)
    target = max_width - 3
    out = []
    used = 0
    for ch in text:
        ch_w = _char_display_width(ch)
        if used + ch_w > target:
            break
        out.append(ch)
        used += ch_w
    return "".join(out) + "..."


def _fit_line_without_bar(label: str, suffixes: collections.abc.Sequence[str], width: int) -> str:
    for suffix in suffixes:
        padded = f" {suffix}"
        avail_label = width - _display_width(padded)
        if avail_label >= 4:
            return f"{_truncate_display(label, avail_label)}{padded}"
        if _display_width(suffix) <= width:
            return suffix
    return _truncate_display(suffixes[-1], width)


class _DownloadProgress:
    def __init__(
        self,
        label: str,
        total_bytes: int | None,
        *,
        stream=None,
        interactive: bool = False,
    ) -> None:
        self.label = label
        self.total = total_bytes if total_bytes is not None and total_bytes > 0 else None
        self.stream = sys.stderr if stream is None else stream
        self.interactive = interactive
        self._disabled = self.stream is None
        self.fill_char, self.empty_char = (
            ("█", "░") if (not self._disabled and _stream_supports_unicode(self.stream)) else ("#", "-")
        )
        self.start = time.monotonic()
        self.last_render = float("-inf")
        self.last_len = 0
        self.downloaded = 0
        self.samples: collections.deque[tuple[float, int]] = collections.deque([(self.start, 0)])

    def _bar(self, ratio: float, bar_width: int) -> str:
        filled = int(bar_width * ratio)
        return self.fill_char * filled + self.empty_char * (bar_width - filled)

    def _speed(self, now: float) -> float:
        cutoff = now - SPEED_WINDOW_SECONDS
        while len(self.samples) > 1 and self.samples[1][0] < cutoff:
            self.samples.popleft()
        t0, b0 = self.samples[0]
        dt = now - t0
        return (self.downloaded - b0) / dt if dt > 1e-6 else 0.0

    def update(self, chunk_size: int) -> None:
        self.downloaded += chunk_size
        if not self.interactive or self._disabled:
            return
        now = time.monotonic()
        if len(self.samples) >= 2 and now - self.samples[-2][0] < 0.05:
            self.samples[-1] = (now, self.downloaded)
        else:
            self.samples.append((now, self.downloaded))
        if now - self.last_render >= PROGRESS_INTERVAL_SECONDS:
            self._render(now, final=False)

    def finish(self) -> tuple[int, float]:
        now = time.monotonic()
        elapsed = max(now - self.start, 1e-6)
        if not self._disabled:
            try:
                if self.interactive:
                    self._render(now, final=True)
                    if not self._disabled:
                        self.stream.write("\n")
                        self.stream.flush()
                    self.last_len = 0
                else:
                    avg_speed = self.downloaded / elapsed
                    self.stream.write(
                        f"{self.label} {_format_bytes(self.downloaded)} "
                        f"in {elapsed:.1f}s ({_format_bytes(avg_speed)}/s)\n"
                    )
                    self.stream.flush()
            except OSError:
                self._disabled = True
        return self.downloaded, elapsed

    def abort(self) -> None:
        if self.interactive and not self._disabled and self.last_len > 0:
            try:
                self.stream.write("\n")
                self.stream.flush()
            except OSError:
                self._disabled = True
            self.last_len = 0

    def _render(self, now: float, *, final: bool) -> None:
        if self._disabled:
            return
        self.last_render = now
        elapsed = max(now - self.start, 1e-6)
        speed = (self.downloaded / elapsed) if final else self._speed(now)
        cols = _terminal_columns(self.stream)
        width = max(cols - 1, 1)
        speed_text = f"{_format_bytes(speed)}/s"
        if self.total is not None:
            ratio = 1.0 if final and self.downloaded >= self.total else min(self.downloaded / self.total, 1.0)
            pct_text = f"{ratio * 100:5.1f}%"
            bytes_text = f"{_format_bytes(self.downloaded)}/{_format_bytes(self.total)}"
            if final:
                time_text = _format_duration(elapsed)
            elif speed > 0 and self.downloaded < self.total:
                time_text = f"ETA {_format_duration((self.total - self.downloaded) / speed)}"
            else:
                time_text = ""
            full_core = f"{pct_text} {bytes_text} {speed_text}" + (f" {time_text}" if time_text else "")
            full_suffix = f" {full_core}"
            min_label_len = min(_display_width(self.label), 12)
            chosen_bar_width = 0
            for candidate in (20, 16, 12, 10):
                if min_label_len + (candidate + 3) + _display_width(full_suffix) <= width:
                    chosen_bar_width = candidate
                    break
            if chosen_bar_width > 0:
                bar_part = f" [{self._bar(ratio, chosen_bar_width)}]"
                avail_label = width - _display_width(bar_part) - _display_width(full_suffix)
                line = f"{_truncate_display(self.label, avail_label)}{bar_part}{full_suffix}"
            else:
                candidates = [full_core, f"{pct_text} {speed_text}" + (f" {time_text}" if time_text else "")]
                if time_text:
                    candidates.append(f"{speed_text} {time_text}")
                candidates.extend((f"{pct_text} {speed_text}", speed_text))
                line = _fit_line_without_bar(self.label, candidates, width)
        else:
            bytes_text = _format_bytes(self.downloaded)
            time_text = _format_duration(elapsed)
            candidates = (
                f"{bytes_text} {speed_text} {time_text}",
                f"{speed_text} {time_text}",
                speed_text,
            )
            line = _fit_line_without_bar(self.label, candidates, width)
        line_width = _display_width(line)
        padding = " " * max(min(self.last_len, width) - line_width, 0)
        try:
            self.stream.write(f"\r{line}{padding}")
            self.stream.flush()
            self.last_len = line_width
        except OSError:
            self._disabled = True


def _parse_content_length(headers: object) -> int | None:
    if headers is None or not hasattr(headers, "get"):
        return None
    transfer_encoding = headers.get("Transfer-Encoding")
    if isinstance(transfer_encoding, str) and "chunked" in transfer_encoding.lower():
        return None
    raw_len = headers.get("Content-Length")
    if not isinstance(raw_len, str):
        return None
    stripped = raw_len.strip()
    if stripped.isascii() and stripped.isdigit():
        parsed_len = int(stripped)
        if parsed_len > 0:
            return parsed_len
    return None


def _http_download(
    url: str,
    destination: pathlib.Path,
    env: dict[str, str],
    *,
    expected_size: int | None = None,
    label: str | None = None,
    emit_progress: bool = False,
    interactive: bool = False,
    progress_stream=None,
) -> tuple[str, int, float]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() != "api.github.com":
        raise ControlError(f"Refusing unsafe GitHub asset URL: {url}")
    request = urllib.request.Request(url, headers=_github_headers(env, "application/octet-stream"))
    opener = _build_url_opener(env, url)
    hasher = hashlib.sha256()
    downloaded = 0
    start_time = time.monotonic()
    progress: _DownloadProgress | None = None
    created = False

    def _cleanup() -> None:
        if created:
            destination.unlink(missing_ok=True)
        if progress is not None:
            with contextlib.suppress(OSError):
                progress.abort()

    try:
        with opener.open(request, timeout=300) as response:
            header_size = _parse_content_length(response.headers)
            total = (
                header_size
                if header_size is not None
                else (expected_size if expected_size is not None and expected_size > 0 else None)
            )
            if emit_progress:
                if sys.stdout is not None:
                    sys.stdout.flush()
                progress = _DownloadProgress(
                    label or destination.name,
                    total,
                    stream=progress_stream,
                    interactive=interactive,
                )
            with destination.open("xb") as output:
                created = True
                while chunk := response.read(DOWNLOAD_CHUNK_SIZE):
                    output.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if progress is not None:
                        progress.update(len(chunk))
    except urllib.error.HTTPError as error:
        _cleanup()
        raise ControlError(f"Failed downloading {destination.name}: HTTP {error.code}") from error
    except (OSError, http.client.HTTPException) as error:
        _cleanup()
        raise ControlError(f"Failed downloading {destination.name}: {error}") from error
    except BaseException:
        _cleanup()
        raise
    if progress is not None:
        downloaded, elapsed = progress.finish()
    else:
        elapsed = max(time.monotonic() - start_time, 1e-6)
    return hasher.hexdigest(), downloaded, elapsed


class _AssetSource:
    def __init__(
        self,
        *,
        from_dir: pathlib.Path | None,
        repo: str | None,
        release_tag: str | None,
        target: str,
        downloads: pathlib.Path,
        env: dict[str, str],
        show_progress: bool = True,
        progress_stream=None,
    ) -> None:
        self.from_dir = from_dir
        self.target = target
        self.repo: str | None = None
        self.downloads = downloads
        self.env = env
        self.show_progress = show_progress
        self.progress_stream = progress_stream
        self.assets: dict[str, str] = {}
        self.asset_sizes: dict[str, int] = {}
        self.downloaded_sha256: dict[str, str] = {}
        self.release_tag = release_tag
        if from_dir is not None:
            if from_dir.is_symlink() or not from_dir.is_dir():
                raise ControlError(f"--from-dir must be a regular directory: {from_dir}")
            return

        assert repo is not None
        slug = _validate_repo_slug(repo, target)
        self.repo = slug
        if release_tag is None:
            api_url = f"https://api.github.com/repos/{slug}/releases/latest"
        else:
            api_url = f"https://api.github.com/repos/{slug}/releases/tags/{urllib.parse.quote(release_tag, safe='')}"
        release = _http_get_json(api_url, env)
        if release.get("draft") is not False or release.get("prerelease") is not False:
            raise ControlError(f"GitHub release from {slug} is a draft, prerelease, or missing release flags")
        tag_name = release.get("tag_name")
        if not isinstance(tag_name, str) or not tag_name:
            raise ControlError(f"GitHub release from {slug} is missing tag_name")
        if release_tag is None:
            expected_re = RESOURCES_TAG_RE if target == "resources" else VERSION_RE
            if not expected_re.fullmatch(tag_name):
                raise ControlError(
                    f"Latest GitHub release tag {tag_name!r} in {slug} does not match expected {target} format"
                )
        elif tag_name != release_tag:
            raise ControlError(f"GitHub release tag mismatch: expected {release_tag!r}, got {tag_name!r}")
        self.release_tag = tag_name
        raw_assets = release.get("assets")
        if not isinstance(raw_assets, list):
            raise ControlError(f"GitHub release {tag_name} returned invalid assets list")
        for asset in raw_assets:
            if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
                raise ControlError(f"Invalid asset entry in GitHub release {tag_name}")
            name = _safe_asset_name(asset["name"])
            url = asset.get("url")
            if name in self.assets or not isinstance(url, str):
                raise ControlError(f"Invalid or duplicate asset {name!r} in GitHub release {tag_name}")
            parsed_url = urllib.parse.urlsplit(url)
            if parsed_url.scheme.lower() != "https" or parsed_url.netloc.lower() != "api.github.com":
                raise ControlError(f"Unsafe asset URL for {name!r} in GitHub release {tag_name}")
            self.assets[name] = url
            raw_size = asset.get("size")
            if type(raw_size) is int and raw_size >= 0:
                self.asset_sizes[name] = raw_size

    def is_remote(self) -> bool:
        return self.from_dir is None

    def is_downloaded(self, name: str) -> bool:
        return self.from_dir is not None or (self.downloads / name).exists()

    def asset_size(self, name: str, fallback: int | None = None) -> int | None:
        size = self.asset_sizes.get(name)
        if type(size) is int and size >= 0:
            return size
        if type(fallback) is int and fallback >= 0:
            return fallback
        return None

    def require_assets(self, names: collections.abc.Iterable[str]) -> None:
        for name in names:
            _safe_asset_name(name)
            if self.is_remote() and name not in self.assets:
                raise ControlError(f"Missing GitHub release asset: {name}")

    def cached_sha256(self, name: str) -> str:
        if name in self.downloaded_sha256:
            return self.downloaded_sha256[name]
        digest = _sha256_file(self.get(name))
        self.downloaded_sha256[name] = digest
        return digest

    def names(self) -> set[str]:
        if self.from_dir is not None:
            return {entry.name for entry in self.from_dir.iterdir()}
        return set(self.assets)

    def get(self, name: str) -> pathlib.Path:
        _safe_asset_name(name)
        if self.from_dir is not None:
            path = self.from_dir / name
            if path.is_symlink() or not path.is_file():
                raise ControlError(f"Missing or unsafe offline asset: {name}")
            return path
        if name not in self.assets:
            raise ControlError(f"Missing GitHub release asset: {name}")
        destination = self.downloads / name
        if not destination.exists():
            digest, _, _ = _http_download(
                self.assets[name],
                destination,
                self.env,
                expected_size=self.asset_size(name),
                emit_progress=False,
            )
            self.downloaded_sha256[name] = digest
        return destination

    def download_and_verify(
        self,
        name: str,
        expected_sha256: str,
        *,
        expected_size: int | None = None,
        label: str | None = None,
    ) -> tuple[pathlib.Path, int, float]:
        _safe_asset_name(name)
        if not self.is_remote():
            path = self.get(name)
            digest = _sha256_file(path)
            if digest != expected_sha256:
                raise ControlError(f"SHA-256 mismatch for {name}")
            return path, path.stat().st_size, 0.0
        if name not in self.assets:
            raise ControlError(f"Missing GitHub release asset: {name}")
        destination = self.downloads / name
        if destination.exists():
            digest = self.cached_sha256(name)
            if digest != expected_sha256:
                destination.unlink(missing_ok=True)
                self.downloaded_sha256.pop(name, None)
                raise ControlError(f"SHA-256 mismatch for {name}")
            return destination, destination.stat().st_size, 0.0
        stream = sys.stderr if self.progress_stream is None else self.progress_stream
        interactive = _progress_is_interactive(
            stream,
            show_progress=self.show_progress,
            env=self.env,
        )
        digest, downloaded, elapsed = _http_download(
            self.assets[name],
            destination,
            self.env,
            expected_size=self.asset_size(name, expected_size),
            label=label or name,
            emit_progress=True,
            interactive=interactive,
            progress_stream=stream,
        )
        if digest != expected_sha256:
            destination.unlink(missing_ok=True)
            raise ControlError(f"SHA-256 mismatch for {name}")
        self.downloaded_sha256[name] = digest
        return destination, downloaded, elapsed


def _manifest_record(record: object, expected_name: str | None = None) -> tuple[str, int, str]:
    if not isinstance(record, dict):
        raise ControlError("Invalid manifest asset record")
    name, size, digest = record.get("bundle"), record.get("size"), record.get("sha256")
    if not isinstance(name, str) or (expected_name is not None and name != expected_name):
        raise ControlError(f"Invalid manifest bundle: {name!r}")
    _safe_asset_name(name)
    if type(size) is not int or size < 0 or not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        raise ControlError(f"Invalid size or SHA-256 for {name}")
    return name, size, digest


def _verify_checksums(source: _AssetSource, required: set[str]) -> dict[str, str]:
    checksums = _read_checksums(source.get("SHA256SUMS"))
    missing = required - checksums.keys()
    if missing:
        raise ControlError(f"SHA256SUMS is missing entries: {', '.join(sorted(missing))}")
    for name, expected in checksums.items():
        if _sha256_file(source.get(name)) != expected:
            raise ControlError(f"SHA-256 mismatch for {name}")
    return checksums


def _download_and_verify_remote(
    source: _AssetSource,
    checksums: dict[str, str],
    ordered_names: collections.abc.Sequence[str],
    size_hints: dict[str, int],
) -> dict[str, str]:
    source.require_assets(checksums.keys())
    for name, expected in checksums.items():
        if source.is_downloaded(name) and source.cached_sha256(name) != expected:
            raise ControlError(f"SHA-256 mismatch for {name}")

    pending: list[str] = []
    seen: set[str] = set()
    for name in ordered_names:
        if name in checksums and name not in seen and not source.is_downloaded(name):
            pending.append(name)
            seen.add(name)
    for name in checksums:
        if name not in seen and not source.is_downloaded(name):
            pending.append(name)
            seen.add(name)

    if pending:
        entries = [(name, source.asset_size(name, size_hints.get(name))) for name in pending]
        known_sizes = [size for _, size in entries if size is not None]
        if len(known_sizes) == len(entries):
            total_str = f"total {_format_bytes(sum(known_sizes))}"
        elif known_sizes:
            total_str = f"total >= {_format_bytes(sum(known_sizes))} (some sizes unknown)"
        else:
            total_str = "total size unknown"
        print(
            f"[{source.target}] Release {source.release_tag} ({source.repo}): "
            f"{len(entries)} file(s) to download, {total_str}"
        )
        for name, size in entries:
            size_text = _format_bytes(size) if size is not None else "unknown size"
            print(f"  - {name} ({size_text})")
        if sys.stdout is not None:
            sys.stdout.flush()

        batch_start = time.monotonic()
        total_downloaded = 0
        total_files = len(entries)
        for index, (name, size) in enumerate(entries, start=1):
            label = f"[{source.target}] [{index}/{total_files}] {name}"
            _, downloaded, _ = source.download_and_verify(
                name,
                checksums[name],
                expected_size=size,
                label=label,
            )
            total_downloaded += downloaded
        batch_elapsed = max(time.monotonic() - batch_start, 1e-6)
        avg_speed = total_downloaded / batch_elapsed
        print(
            f"[{source.target}] Downloaded {total_files} file(s) "
            f"({_format_bytes(total_downloaded)}) in {batch_elapsed:.1f}s "
            f"({_format_bytes(avg_speed)}/s)."
        )
    return checksums


def _cached_preview_image(existing_roots: list[pathlib.Path], relative: str, size: int, digest: str) -> pathlib.Path | None:
    for root in existing_roots:
        candidate = root / "previews" / relative
        cursor = root
        unsafe = False
        for part in candidate.relative_to(root).parts:
            cursor = cursor / part
            if cursor.is_symlink():
                unsafe = True
                break
        if unsafe or not candidate.is_file():
            continue
        if candidate.stat().st_size == size and _sha256_file(candidate) == digest:
            return candidate
    return None


def _link_or_copy(source: pathlib.Path, target: pathlib.Path) -> None:
    try:
        if os.link in os.supports_follow_symlinks:
            os.link(source, target, follow_symlinks=False)
        else:
            os.link(source, target)
    except (OSError, NotImplementedError):
        with source.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)


def _extract_zip(
    zip_path: pathlib.Path,
    target_dir: pathlib.Path,
    *,
    existing_roots: list[pathlib.Path] = (),
    shard_files: list[str] | None = None,
) -> None:
    seen: set[str] = set()
    files: set[str] = set()
    dirs: set[str] = set()
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.infolist():
            name = member.filename.rstrip("/") if member.is_dir() else member.filename
            _safe_relative_path(name)
            mode = member.external_attr >> 16
            kind = stat.S_IFMT(mode)
            if kind not in (0, stat.S_IFDIR if member.is_dir() else stat.S_IFREG):
                raise ControlError(f"Unsafe ZIP member type in {zip_path.name}: {member.filename}")
            if name in seen:
                raise ControlError(f"Duplicate ZIP member in {zip_path.name}: {name}")
            parents = pathlib.PurePosixPath(name).parents
            if any(str(parent) in files for parent in parents):
                raise ControlError(f"ZIP file/directory collision in {zip_path.name}: {name}")
            if not member.is_dir() and (
                name in dirs or any(existing.startswith(f"{name}/") for existing in seen)
            ):
                raise ControlError(f"ZIP file/directory collision in {zip_path.name}: {name}")
            seen.add(name)
            output = target_dir / name
            if member.is_dir():
                dirs.add(name)
                output.mkdir(parents=True, exist_ok=True)
                continue
            files.add(name)
            output.parent.mkdir(parents=True, exist_ok=True)
            if output.exists() or output.is_symlink():
                raise ControlError(f"Duplicate extracted file: {name}")
            image_match = IMAGE_PATH_RE.fullmatch(name) if target_dir.name == "previews" else None
            if image_match and image_match.group(1) != image_match.group(2)[:2]:
                raise ControlError(f"Invalid content-addressed preview path: {name}")
            expected_digest = image_match.group(2) if image_match else None
            cached = (
                _cached_preview_image(list(existing_roots), name, member.file_size, expected_digest)
                if expected_digest
                else None
            )
            hasher = hashlib.sha256()
            with archive.open(member) as source:
                if cached is not None:
                    while chunk := source.read(STREAM_CHUNK_SIZE):
                        hasher.update(chunk)
                else:
                    with output.open("xb") as dst:
                        while chunk := source.read(STREAM_CHUNK_SIZE):
                            dst.write(chunk)
                            if expected_digest:
                                hasher.update(chunk)
            if expected_digest and hasher.hexdigest() != expected_digest:
                raise ControlError(f"Preview WebP digest mismatch: {name}")
            if cached is not None:
                _link_or_copy(cached, output)

    if shard_files is not None:
        if not all(isinstance(entry, str) for entry in shard_files):
            raise ControlError(f"Invalid preview shard file list for {zip_path.name}")
        expected = {_safe_relative_path(entry) for entry in shard_files}
        if len(expected) != len(shard_files) or files != expected:
            raise ControlError(f"Preview shard members do not match manifest: {zip_path.name}")
        if not all(IMAGE_PATH_RE.fullmatch(entry) for entry in expected):
            raise ControlError(f"Invalid preview shard image path in {zip_path.name}")


def _install_resources_into(
    source: _AssetSource,
    stage: pathlib.Path,
    release_tag: str,
    existing_roots: list[pathlib.Path],
) -> None:
    if source.is_remote():
        print(f"[{source.target}] Fetching release metadata...")
    checksums = _read_checksums(source.get("SHA256SUMS"))
    manifest_path = source.get("manifest.json")
    manifest_digest = source.cached_sha256("manifest.json") if source.is_remote() else _sha256_file(manifest_path)
    if "manifest.json" not in checksums or manifest_digest != checksums["manifest.json"]:
        raise ControlError("Missing or mismatched SHA-256 for manifest.json")
    manifest = _read_json_object(manifest_path, "manifest.json")
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 2:
        raise ControlError("Resource manifest schema_version must be 2")
    if manifest.get("release_tag") != release_tag:
        raise ControlError(f"Resource manifest release_tag mismatch: expected {release_tag!r}")
    modules = manifest.get("modules")
    if not isinstance(modules, dict) or not all(module in modules for module in ALL_RESOURCE_MODULES):
        raise ControlError("Resource manifest is missing required modules")
    archives: list[tuple[str, str, dict]] = []
    for module in ALL_RESOURCE_MODULES:
        record = modules[module]
        name, _, _ = _manifest_record(record, f"{module}-bundle.zip")
        archives.append((module, name, record))
    shards = modules["previews"].get("shards")
    if not isinstance(shards, list):
        raise ControlError("Resource manifest has invalid preview shards list")
    for shard in shards:
        name, _, _ = _manifest_record(shard)
        if not SHARD_NAME_RE.fullmatch(name) or not isinstance(shard.get("files"), list):
            raise ControlError(f"Invalid preview shard entry: {name}")
        archives.append(("previews", name, shard))
    names = [name for _, name, _ in archives]
    if len(set(names)) != len(names):
        raise ControlError("Duplicate archive entry in resource manifest")

    if source.is_remote():
        missing = {"manifest.json", *names} - checksums.keys()
        if missing:
            raise ControlError(f"SHA256SUMS is missing entries: {', '.join(sorted(missing))}")
        size_hints: dict[str, int] = {}
        for _, name, record in archives:
            _, expected_size, expected_sha = _manifest_record(record)
            size_hints[name] = expected_size
            if checksums[name] != expected_sha:
                raise ControlError(f"Manifest size or SHA-256 mismatch: {name}")
        verified = _download_and_verify_remote(source, checksums, names, size_hints)
        print(f"[{source.target}] Extracting and validating release...")
    else:
        verified = _verify_checksums(source, {"manifest.json", *names})
    for _, name, record in archives:
        _, expected_size, expected_sha = _manifest_record(record)
        path = source.get(name)
        if path.stat().st_size != expected_size or verified[name] != expected_sha:
            raise ControlError(f"Manifest size or SHA-256 mismatch: {name}")

    for module, name, record in archives:
        module_dir = stage / module
        module_dir.mkdir(exist_ok=True)
        _extract_zip(
            source.get(name),
            module_dir,
            existing_roots=existing_roots,
            shard_files=record.get("files") if SHARD_NAME_RE.fullmatch(name) else None,
        )
    previews_manifest = _read_json_object(stage / "previews" / "manifest.json", "previews/manifest.json")
    if previews_manifest.get("shards") != shards:
        raise ControlError("previews/manifest.json shards do not match release manifest")
    _check_sqlite_databases(stage)
    shutil.copyfile(manifest_path, stage / "manifest.json")


def _validate_admin_web_manifest(manifest: dict, archive_name: str, expected_sha: str) -> None:
    if manifest.get("base_path") != "/admin/":
        raise ControlError("admin-web manifest base_path must be '/admin/'")
    if manifest.get("filename") != archive_name:
        raise ControlError("admin-web manifest filename does not match ZIP archive")
    if manifest.get("sha256") != expected_sha:
        raise ControlError("admin-web manifest sha256 does not match ZIP archive")


def _install_admin_web_into(source: _AssetSource, stage: pathlib.Path) -> None:
    zips = sorted(name for name in source.names() if name.lower().endswith(".zip"))
    if len(zips) != 1:
        raise ControlError(f"admin-web release must contain exactly one ZIP archive (found {len(zips)})")
    archive_name = zips[0]
    if source.is_remote():
        print(f"[{source.target}] Fetching release metadata...")
        checksums = _read_checksums(source.get("SHA256SUMS"))
        missing = {archive_name, "manifest.json"} - checksums.keys()
        if missing:
            raise ControlError(f"SHA256SUMS is missing entries: {', '.join(sorted(missing))}")
        manifest_path = source.get("manifest.json")
        if source.cached_sha256("manifest.json") != checksums["manifest.json"]:
            raise ControlError("SHA-256 mismatch for manifest.json")
        manifest = _read_json_object(manifest_path, "manifest.json")
        _validate_admin_web_manifest(manifest, archive_name, checksums[archive_name])
        _download_and_verify_remote(source, checksums, [archive_name], {})
        print(f"[{source.target}] Extracting and validating release...")
    else:
        checksums = _verify_checksums(source, {archive_name, "manifest.json"})
        manifest = _read_json_object(source.get("manifest.json"), "manifest.json")
        _validate_admin_web_manifest(manifest, archive_name, checksums[archive_name])
    _extract_zip(source.get(archive_name), stage)
    index_path = stage / "index.html"
    if not index_path.is_file() or index_path.stat().st_size == 0:
        raise ControlError("admin-web release is missing a non-empty root index.html")


def _existing_resource_dirs(tree_dir: pathlib.Path) -> list[pathlib.Path]:
    result: list[pathlib.Path] = []
    if not tree_dir.is_dir():
        return result
    for entry in sorted(tree_dir.iterdir(), key=lambda p: p.stat().st_mtime_ns, reverse=True):
        if entry.is_dir() and not entry.is_symlink() and VERSION_RE.fullmatch(entry.name):
            result.append(entry.resolve())
    return result


def pull_asset(
    deploy_dir: pathlib.Path,
    target: str,
    *,
    version: str | None = None,
    from_dir: pathlib.Path | None = None,
    activate: bool = True,
    env: dict[str, str] | None = None,
    show_progress: bool = True,
    progress_stream=None,
) -> dict:
    effective_env = load_effective_env(deploy_dir, require_env_file=False) if env is None else env
    tree_dir = _ensure_tree_dir(deploy_dir / target)

    if from_dir is not None and version is None:
        if target == "resources":
            manifest = _read_json_object(from_dir / "manifest.json", "offline manifest.json")
            raw_tag = manifest.get("release_tag")
            if not isinstance(raw_tag, str) or not RESOURCES_TAG_RE.fullmatch(raw_tag):
                raise ControlError(
                    "Offline resources manifest.json must contain a valid vX.Y.Z-resources release_tag"
                )
            dir_name, release_tag = _normalize_version_spec(target, raw_tag)
        else:
            raise ControlError("--version is required when importing admin-web with --from-dir")
    elif version is not None:
        dir_name, release_tag = _normalize_version_spec(target, version)
    else:
        dir_name, release_tag = None, None

    if dir_name is not None:
        existing = tree_dir / dir_name
        if existing.exists() or existing.is_symlink():
            validate_asset_dir(tree_dir, target, dir_name)
            print(f"[{target}] Reusing verified local version {dir_name}.")
            if activate:
                descriptor_path = tree_dir / "current.json"
                source_label = "offline" if from_dir is not None else "github"
                if descriptor_path.is_file():
                    with contextlib.suppress(ControlError):
                        previous = _read_current_descriptor(tree_dir, target)
                        if previous["active"] == dir_name:
                            source_label = previous["source"]
                return _write_current_descriptor(tree_dir, target, dir_name, source_label)
            return {"active": dir_name, "reused": True}

    repo = None
    if from_dir is None:
        repo_key = ENV_REPO_KEYS[target]
        repo = effective_env.get(repo_key, "").strip() or DEFAULT_REPOS[target]

    source_kind = "offline" if from_dir is not None else "github"
    if from_dir is None:
        print(f"[{target}] Resolving release from {repo} ({release_tag or 'latest'})...")
    with tempfile.TemporaryDirectory(prefix=".downloads-", dir=tree_dir) as downloads_tmp:
        source = _AssetSource(
            from_dir=from_dir,
            repo=repo,
            release_tag=release_tag,
            target=target,
            downloads=pathlib.Path(downloads_tmp),
            env=effective_env,
            show_progress=show_progress,
            progress_stream=progress_stream,
        )
        assert source.release_tag is not None
        dir_name, release_tag = _normalize_version_spec(target, source.release_tag)
        final_dir = tree_dir / dir_name
        if final_dir.exists() or final_dir.is_symlink():
            validate_asset_dir(tree_dir, target, dir_name)
            print(f"[{target}] Reusing verified local version {dir_name}.")
            if activate:
                source_label = source_kind
                descriptor_path = tree_dir / "current.json"
                if descriptor_path.is_file():
                    with contextlib.suppress(ControlError):
                        previous = _read_current_descriptor(tree_dir, target)
                        if previous["active"] == dir_name:
                            source_label = previous["source"]
                return _write_current_descriptor(tree_dir, target, dir_name, source_label)
            return {"active": dir_name, "reused": True}

        stage = pathlib.Path(tempfile.mkdtemp(prefix=f".staging-{dir_name}-", dir=tree_dir))
        try:
            if target == "resources":
                _install_resources_into(source, stage, release_tag, _existing_resource_dirs(tree_dir))
            else:
                _install_admin_web_into(source, stage)
            os.rename(stage, final_dir)
        finally:
            if stage.exists() or stage.is_symlink():
                shutil.rmtree(stage)

    validate_asset_dir(tree_dir, target, dir_name)
    print(f"[{target}] Installed verified version {dir_name} ({release_tag}) from {source_kind}.")
    if activate:
        descriptor = _write_current_descriptor(tree_dir, target, dir_name, source_kind)
        print(f"[{target}] Active version set to {dir_name}. Run `python3 npps4-ctl.py restart` to apply.")
        return descriptor
    print(f"[{target}] Downloaded without activating (--no-activate).")
    return {"active": dir_name, "release_tag": release_tag, "source": source_kind, "activated": False}


def use_asset(deploy_dir: pathlib.Path, target: str, selector: str) -> dict:
    dir_name, _ = _validate_target_selector(target, selector)
    tree_dir = _ensure_tree_dir(deploy_dir / target)
    validate_asset_dir(tree_dir, target, dir_name)
    source = "staging" if dir_name == "staging" else "offline"
    descriptor_path = tree_dir / "current.json"
    if dir_name != "staging" and descriptor_path.is_file():
        with contextlib.suppress(ControlError):
            previous = _read_current_descriptor(tree_dir, target)
            if previous["active"] == dir_name:
                source = previous["source"]
    descriptor = _write_current_descriptor(tree_dir, target, dir_name, source)
    print(f"[{target}] Active version switched to {dir_name}. Run `python3 npps4-ctl.py restart` to apply.")
    return descriptor


def list_assets(deploy_dir: pathlib.Path) -> dict[str, dict]:
    report: dict[str, dict] = {}
    for target in TARGETS:
        tree_dir = deploy_dir / target
        active = None
        descriptor = None
        if (tree_dir / "current.json").is_file():
            try:
                descriptor = _read_current_descriptor(tree_dir, target)
                active = descriptor["active"]
            except ControlError as error:
                descriptor = {"error": str(error)}
        versions: list[str] = []
        if tree_dir.is_dir() and not tree_dir.is_symlink():
            version_dirs = sorted(
                (entry.name for entry in tree_dir.iterdir() if entry.is_dir() and not entry.is_symlink() and VERSION_RE.fullmatch(entry.name)),
                reverse=True,
            )
            versions.extend(version_dirs)
            if (tree_dir / "staging").is_dir() and not (tree_dir / "staging").is_symlink():
                versions.append("staging")
        report[target] = {"active": active, "descriptor": descriptor, "versions": versions}
        print(f"{target}:")
        if not versions:
            print("  (no local versions)")
        for item in versions:
            marker = "*" if item == active else " "
            suffix = ""
            if item == active and isinstance(descriptor, dict) and descriptor.get("source"):
                suffix = f" (active, source={descriptor['source']})"
            print(f"  {marker} {item}{suffix}")
        if isinstance(descriptor, dict) and descriptor.get("error"):
            print(f"  ! current.json invalid: {descriptor['error']}")
    return report


def prune_assets(deploy_dir: pathlib.Path, target: str, keep: int) -> dict[str, list[str]]:
    if keep < 1:
        raise ControlError("--keep must be at least 1")
    selected = TARGETS if target == "all" else (target,)
    removed: dict[str, list[str]] = {}
    for name in selected:
        tree_dir = deploy_dir / name
        removed[name] = []
        if not tree_dir.is_dir() or tree_dir.is_symlink():
            continue
        active: str | None = None
        if (tree_dir / "current.json").is_file():
            active = _read_current_descriptor(tree_dir, name)["active"]
        candidates = sorted(
            (
                entry
                for entry in tree_dir.iterdir()
                if entry.is_dir() and not entry.is_symlink() and VERSION_RE.fullmatch(entry.name)
            ),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        retained: set[str] = set()
        if active is not None and VERSION_RE.fullmatch(active):
            retained.add(active)
        for entry in candidates:
            if entry.name in retained:
                continue
            if len(retained) < keep:
                retained.add(entry.name)
                continue
            shutil.rmtree(entry)
            removed[name].append(entry.name)
            print(f"[{name}] Pruned old version {entry.name}.")
        if not removed[name]:
            print(f"[{name}] Nothing to prune.")
    return removed


def _reject_deprecated_static_assets(static_cfg: dict, env: dict[str, str]) -> None:
    for key in static_cfg:
        if isinstance(key, str) and key.lower() in ("dir", "github"):
            raise ControlError(f"static_assets.{key.lower()} is deprecated; use base_dir, overlay_db, and compiled_dir")
    prefix = "NPPS4_CONFIG_STATIC_ASSETS_"
    for name in env:
        upper = name.upper()
        if upper == prefix + "DIR":
            raise ControlError("NPPS4_CONFIG_STATIC_ASSETS_DIR is deprecated")
        if upper == prefix + "GITHUB" or upper.startswith(prefix + "GITHUB_"):
            raise ControlError("NPPS4_CONFIG_STATIC_ASSETS_GITHUB is deprecated")


def validate_host_config(deploy_dir: pathlib.Path, env: dict[str, str]) -> dict[str, pathlib.Path]:
    """Validate config/config.toml, /keys private key, and active current.json targets."""
    config_path = deploy_dir / "config" / "config.toml"
    if config_path.is_symlink() or not config_path.is_file():
        raise ControlError(f"Missing configuration file: {config_path}")
    try:
        with config_path.open("rb") as stream:
            parsed = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ControlError(f"Invalid config.toml: {error}") from error

    static_cfg = parsed.get("static_assets", {})
    if not isinstance(static_cfg, dict):
        raise ControlError("[static_assets] must be a TOML table")
    _reject_deprecated_static_assets(static_cfg, env)
    for field, expected in EXPECTED_STATIC_ASSETS.items():
        if static_cfg.get(field) != expected:
            raise ControlError(f"[static_assets] {field} must be {expected!r}")

    main_cfg = parsed.get("main", {})
    if not isinstance(main_cfg, dict):
        raise ControlError("[main] must be a TOML table")
    key_fields = [name for name in ("server_private_key", "pkey") if name in main_cfg]
    if len(key_fields) != 1 or not isinstance(main_cfg[key_fields[0]], str):
        raise ControlError("Set exactly one [main].server_private_key inside /keys/")
    raw_key_path = main_cfg[key_fields[0]]
    posix_key = pathlib.PurePosixPath(raw_key_path)
    if (
        not posix_key.is_absolute()
        or posix_key.parts[:2] != ("/", "keys")
        or len(posix_key.parts) < 3
        or ".." in posix_key.parts
        or "\\" in raw_key_path
    ):
        raise ControlError("[main].server_private_key must be an absolute path inside /keys/")

    keys_dir = deploy_dir / "keys"
    if keys_dir.is_symlink() or not keys_dir.is_dir():
        raise ControlError(f"Missing keys directory: {keys_dir}")
    keys_root = keys_dir.resolve(strict=True)
    host_key = keys_root.joinpath(*posix_key.parts[2:])
    if not host_key.exists() and not host_key.is_symlink():
        raise ControlError(f"Server private key file does not exist: {host_key}")
    resolved_key = host_key.resolve(strict=True)
    if not resolved_key.is_relative_to(keys_root) or resolved_key == keys_root or not resolved_key.is_file():
        raise ControlError("[main].server_private_key escapes host keys/ directory")
    if resolved_key.stat().st_size == 0:
        raise ControlError(f"Server private key file is empty: {host_key}")

    active_dirs: dict[str, pathlib.Path] = {}
    for target in TARGETS:
        tree_dir = deploy_dir / target
        descriptor = _read_current_descriptor(tree_dir, target)
        active_dirs[target] = validate_asset_dir(tree_dir, target, descriptor["active"])
    return active_dirs


def _parse_docker_load_output(output: str) -> str:
    loaded: list[str] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        match = LOADED_IMAGE_RE.fullmatch(line) or LOADED_IMAGE_ID_RE.fullmatch(line)
        if match is not None:
            loaded.append(match.group(1))
    if len(loaded) != 1:
        raise ControlError(
            f"Expected docker load to load exactly 1 image, got {len(loaded)}: {loaded or output.strip()!r}"
        )
    return loaded[0]


def _docker_base_cmd(use_sudo: bool) -> list[str]:
    if use_sudo:
        if os.name != "posix":
            raise ControlError("--sudo is only supported on POSIX systems")
        return ["sudo", f"--preserve-env={','.join(SUDO_PRESERVE_ENV)}", "docker"]
    return ["docker"]


def _run_docker(
    use_sudo: bool,
    args: collections.abc.Sequence[str],
    *,
    env: dict[str, str] | None = None,
    cwd: pathlib.Path | None = None,
    capture_output: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    command = [*_docker_base_cmd(use_sudo), *args]
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=capture_output,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise ControlError(f"Command failed ({result.returncode}): {' '.join(command)}{suffix}")
    return result


def _require_docker(use_sudo: bool) -> None:
    if use_sudo:
        if os.name != "posix":
            raise ControlError("--sudo is only supported on POSIX systems")
        if shutil.which("sudo") is None:
            raise ControlError("sudo is not installed")
    if shutil.which("docker") is None:
        raise ControlError("Docker is required")
    _run_docker(use_sudo, ["compose", "version"], capture_output=True)


def _resolve_image_plan(
    deploy_dir: pathlib.Path,
    env: dict[str, str],
    *,
    image_file: pathlib.Path | None,
    image_ref: str | None,
    force_pull: bool,
) -> tuple[str, str, str]:
    """Return (mode, value, server_pull_mode)."""
    if image_file is not None:
        if not image_file.name.lower().endswith(ARCHIVE_SUFFIXES):
            raise ControlError(f"--image-file must end with {', '.join(ARCHIVE_SUFFIXES)}: {image_file}")
        if image_file.is_symlink() or not image_file.is_file():
            raise ControlError(f"Image archive file not found or is a symlink: {image_file}")
        return "file", str(image_file), "never"
    if image_ref is not None:
        value = image_ref.strip()
        if not value:
            raise ControlError("--image must be non-empty")
        return "ref", value, "always" if force_pull else "local"
    env_file = env.get("SERVER_IMAGE_FILE", "").strip()
    if env_file:
        path = pathlib.Path(env_file)
        if not path.is_absolute():
            path = deploy_dir / path
        if not path.name.lower().endswith(ARCHIVE_SUFFIXES):
            raise ControlError(f"SERVER_IMAGE_FILE must end with {', '.join(ARCHIVE_SUFFIXES)}: {path}")
        if path.is_symlink() or not path.is_file():
            raise ControlError(f"SERVER_IMAGE_FILE not found or is a symlink: {path}")
        return "file", str(path), "never"
    env_image = env.get("SERVER_IMAGE", "").strip()
    if env_image:
        return "env", env_image, "always" if force_pull else "missing"
    raise ControlError("Set SERVER_IMAGE (or SERVER_IMAGE_FILE) in .env, or pass --image / --image-file")


def _read_tunnel_url(deploy_dir: pathlib.Path, expected_container: str = "") -> str | None:
    runtime = deploy_dir / "runtime"
    url_file = runtime / "tunnel-url.txt"
    state_file = runtime / "tunnel-state.json"
    if not url_file.is_file() or not state_file.is_file():
        return None
    try:
        lines = url_file.read_text(encoding="utf-8").splitlines()
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not lines or not isinstance(state, dict):
        return None
    url = lines[0].strip()
    if not TUNNEL_URL_RE.fullmatch(url):
        return None
    if state.get("status") != "ready" or state.get("url") != url:
        return None
    if expected_container:
        container_id = state.get("container_id", "")
        if not isinstance(container_id, str) or container_id != expected_container[:12]:
            return None
    return url


def _compose_env_for_utility(deploy_dir: pathlib.Path) -> dict[str, str]:
    env = load_effective_env(deploy_dir, require_env_file=False)
    if not env.get("SERVER_IMAGE", "").strip():
        env["SERVER_IMAGE"] = "npps4:local"
    for target, var in (("resources", "ACTIVE_RESOURCES_DIR"), ("admin-web", "ACTIVE_ADMIN_WEB_DIR")):
        if var in env and env[var]:
            continue
        tree_dir = deploy_dir / target
        active_path = tree_dir / "staging"
        if (tree_dir / "current.json").is_file():
            with contextlib.suppress(ControlError):
                active = _read_current_descriptor(tree_dir, target)["active"]
                active_path = tree_dir / active
        env[var] = str(active_path)
    return env


def _tunnel_ready_timeout(env: dict[str, str]) -> int:
    raw = env.get("TUNNEL_READY_TIMEOUT", "").strip() or "45"
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})", raw):
        raise ControlError("TUNNEL_READY_TIMEOUT must be a nonnegative whole number")
    return int(raw)


def _wait_for_tunnel(deploy_dir: pathlib.Path, use_sudo: bool, env: dict[str, str], timeout: int, expected_container: str) -> None:
    deadline = time.monotonic() + timeout
    while True:
        url = _read_tunnel_url(deploy_dir, expected_container)
        if url is not None:
            print(f"Temporary public URL: {url}")
            print(f"Client configuration URL: {url}/server_info.json")
            print(f"Admin URL: {url}/admin/")
            print("Saved to: ./runtime/tunnel-url.txt")
            return
        exited = _run_docker(
            use_sudo,
            ["compose", "--profile", "temp-tunnel", "ps", "--status", "exited", "--services", "tunnel"],
            cwd=deploy_dir,
            env=env,
            capture_output=True,
        )
        if "tunnel" in exited.stdout.splitlines():
            raise ControlError("The tunnel exited. Run `python3 npps4-ctl.py logs tunnel`.")
        if time.monotonic() >= deadline:
            raise ControlError(f"The tunnel was not ready after {timeout} seconds. Run `python3 npps4-ctl.py logs tunnel`.")
        time.sleep(1)


def _start_or_restart(
    deploy_dir: pathlib.Path,
    *,
    use_sudo: bool,
    temporary_url: bool,
    image_file: pathlib.Path | None,
    image_ref: str | None,
    force_pull: bool,
) -> None:
    env = load_effective_env(deploy_dir, require_env_file=True)
    active_dirs = validate_host_config(deploy_dir, env)
    mode, image_value, pull_mode = _resolve_image_plan(
        deploy_dir, env, image_file=image_file, image_ref=image_ref, force_pull=force_pull
    )
    _require_docker(use_sudo)

    timeout = _tunnel_ready_timeout(env) if temporary_url else 0
    previous_container = ""
    if mode == "file":
        loaded = _run_docker(use_sudo, ["load", "-i", image_value], capture_output=True)
        resolved_image = _parse_docker_load_output(loaded.stdout)
        print(f"Loaded image from {image_value}: {resolved_image}")
    else:
        resolved_image = image_value

    compose_env = dict(
        env,
        SERVER_IMAGE=resolved_image,
        ACTIVE_RESOURCES_DIR=str(active_dirs["resources"]),
        ACTIVE_ADMIN_WEB_DIR=str(active_dirs["admin-web"]),
    )
    profile_args = ["--profile", "temp-tunnel"] if temporary_url else []

    _run_docker(use_sudo, ["compose", *profile_args, "config", "--quiet"], cwd=deploy_dir, env=compose_env)

    if temporary_url:
        ps = _run_docker(
            use_sudo,
            ["compose", "--profile", "temp-tunnel", "ps", "--status", "running", "--quiet", "tunnel"],
            cwd=deploy_dir,
            env=compose_env,
            capture_output=True,
        )
        previous_container = ps.stdout.strip()

    if pull_mode == "local":
        check = _run_docker(use_sudo, ["image", "inspect", resolved_image], capture_output=True, check=False)
        if check.returncode != 0:
            raise ControlError(
                f"Local image {resolved_image!r} was not found. Pass --pull to fetch it from a registry."
            )
    elif pull_mode in ("missing", "always"):
        _run_docker(
            use_sudo,
            ["compose", *profile_args, "pull", "--policy", pull_mode, "npps4"],
            cwd=deploy_dir,
            env=compose_env,
        )

    caddy_policy = "always" if force_pull else "missing"
    _run_docker(
        use_sudo,
        ["compose", *profile_args, "pull", "--policy", caddy_policy, "caddy"],
        cwd=deploy_dir,
        env=compose_env,
    )

    if temporary_url:
        tunnel_inspect = _run_docker(use_sudo, ["image", "inspect", "npps4-tunnel:local"], capture_output=True, check=False)
        if tunnel_inspect.returncode != 0:
            _run_docker(
                use_sudo,
                ["compose", "--profile", "temp-tunnel", "build", "tunnel"],
                cwd=deploy_dir,
                env=compose_env,
            )

    (deploy_dir / "data").mkdir(parents=True, exist_ok=True)
    if temporary_url:
        (deploy_dir / "runtime").mkdir(parents=True, exist_ok=True)

    _run_docker(
        use_sudo,
        ["compose", "--profile", "temp-tunnel", "stop", "caddy", "admin-api", "npps4"],
        cwd=deploy_dir,
        env=compose_env,
    )
    try:
        for service in ("npps4", "admin-api", "caddy"):
            _run_docker(
                use_sudo,
                [
                    "compose",
                    *profile_args,
                    "up",
                    "-d",
                    "--no-deps",
                    "--no-build",
                    "--pull",
                    "never",
                    "--wait",
                    "--wait-timeout",
                    WAIT_TIMEOUT_SECONDS,
                    service,
                ],
                cwd=deploy_dir,
                env=compose_env,
            )
    except ControlError:
        _run_docker(
            use_sudo,
            ["compose", "--profile", "temp-tunnel", "stop", "caddy", "admin-api", "npps4"],
            cwd=deploy_dir,
            env=compose_env,
            check=False,
        )
        raise ControlError(
            "A service did not become ready; consumers were stopped. Inspect logs with `python3 npps4-ctl.py logs`."
        ) from None

    if temporary_url:
        if not previous_container:
            (deploy_dir / "runtime" / "tunnel-url.txt").unlink(missing_ok=True)
        _run_docker(
            use_sudo,
            ["compose", "--profile", "temp-tunnel", "up", "-d", "--no-deps", "--no-build", "--pull", "never", "tunnel"],
            cwd=deploy_dir,
            env=compose_env,
        )
        current = _run_docker(
            use_sudo,
            ["compose", "--profile", "temp-tunnel", "ps", "--all", "--quiet", "tunnel"],
            cwd=deploy_dir,
            env=compose_env,
            capture_output=True,
        )
        current_container = current.stdout.strip()
        if not current_container:
            raise ControlError("The tunnel container is missing. Run `python3 npps4-ctl.py logs tunnel`.")
        expected_container = current_container if previous_container and current_container != previous_container else ""
        _wait_for_tunnel(deploy_dir, use_sudo, compose_env, timeout, expected_container)


def _extract_sudo_flag(argv: collections.abc.Sequence[str]) -> tuple[bool, list[str]]:
    use_sudo = False
    remaining: list[str] = []
    passthrough = False
    for token in argv:
        if token == "--":
            passthrough = True
            remaining.append(token)
            continue
        if not passthrough and token == "--sudo":
            use_sudo = True
            continue
        remaining.append(token)
    return use_sudo, remaining


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="npps4-ctl.py",
        description="Manage NPPS4 host resources and Docker Compose services.",
    )
    parser.add_argument("--sudo", action="store_true", help="Prefix Docker commands with sudo (POSIX only)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    assets_parser = subparsers.add_parser("assets", help="Manage host resources and admin-web (no Docker required)")
    assets_sub = assets_parser.add_subparsers(dest="assets_command", required=True)

    pull_parser = assets_sub.add_parser("pull", help="Download or import verified releases")
    pull_parser.add_argument("target", nargs="?", choices=("resources", "admin-web", "all"), default="all")
    pull_parser.add_argument("--version", help="Exact release version (vX.Y.Z or vX.Y.Z-resources for resources)")
    pull_parser.add_argument("--from-dir", type=pathlib.Path, help="Import from a local offline release directory")
    pull_parser.add_argument("--no-activate", action="store_true", help="Install without updating current.json")
    pull_parser.add_argument("--no-progress", action="store_true", help="Disable interactive download progress bar")

    use_parser = assets_sub.add_parser("use", help="Switch active version in current.json")
    use_parser.add_argument("target", choices=TARGETS)
    use_parser.add_argument("version", help="vX.Y.Z or staging")

    assets_sub.add_parser("list", help="List local asset versions and active descriptors")

    prune_parser = assets_sub.add_parser("prune", help="Delete oldest inactive vX.Y.Z versions")
    prune_parser.add_argument("target", nargs="?", choices=("resources", "admin-web", "all"), default="all")
    prune_parser.add_argument("--keep", required=True, type=int, help="Number of vX.Y.Z versions to retain per tree")

    for name in ("start", "restart"):
        cmd = subparsers.add_parser(name, help=f"{name.capitalize()} NPPS4 services")
        cmd.add_argument("--use-temporary-url", action="store_true", help="Enable the optional Cloudflare quick tunnel")
        img_group = cmd.add_mutually_exclusive_group()
        img_group.add_argument("--image-file", type=pathlib.Path, help="Load a single-image .tar/.tar.gz/.tgz archive")
        img_group.add_argument("--image", help="Use an explicit server image reference (local unless --pull)")
        cmd.add_argument("--pull", action="store_true", help="Force pulling images from remote registries")

    subparsers.add_parser("stop", help="Stop all services including tunnel")
    subparsers.add_parser("status", help="Show container status and active host assets")
    subparsers.add_parser("url", help="Print the ready temporary tunnel URL")

    logs_parser = subparsers.add_parser("logs", help="Show service logs")
    logs_parser.add_argument("service", nargs="?", choices=SERVICES)
    logs_parser.add_argument("-f", "--follow", action="store_true", help="Follow log output")
    return parser


def run(argv: collections.abc.Sequence[str] | None = None, *, deploy_dir: pathlib.Path | None = None) -> int:
    root = DEPLOY_DIR if deploy_dir is None else deploy_dir
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    use_sudo, cleaned = _extract_sudo_flag(raw_argv)
    parser = build_parser()
    args = parser.parse_args(cleaned)
    try:
        if use_sudo and os.name != "posix":
            raise ControlError("--sudo is only supported on POSIX systems")

        if args.command == "assets":
            if args.assets_command == "pull":
                if (args.version is not None or args.from_dir is not None) and args.target == "all":
                    raise ControlError("Specify a single target (resources or admin-web) with --version or --from-dir")
                env = load_effective_env(root, require_env_file=False)
                selected = TARGETS if args.target == "all" else (args.target,)
                for target in selected:
                    pull_asset(
                        root,
                        target,
                        version=args.version,
                        from_dir=args.from_dir,
                        activate=not args.no_activate,
                        env=env,
                        show_progress=not args.no_progress,
                    )
                return 0
            if args.assets_command == "use":
                use_asset(root, args.target, args.version)
                return 0
            if args.assets_command == "list":
                list_assets(root)
                return 0
            if args.assets_command == "prune":
                prune_assets(root, args.target, args.keep)
                return 0

        if args.command == "url":
            url = _read_tunnel_url(root)
            if url is None:
                raise ControlError("A temporary tunnel URL is not ready.")
            print(url)
            return 0

        if args.command in ("start", "restart"):
            _start_or_restart(
                root,
                use_sudo=use_sudo,
                temporary_url=bool(args.use_temporary_url),
                image_file=args.image_file,
                image_ref=args.image,
                force_pull=bool(args.pull),
            )
            return 0

        _require_docker(use_sudo)
        env = _compose_env_for_utility(root)
        if args.command == "stop":
            _run_docker(use_sudo, ["compose", "--profile", "temp-tunnel", "stop"], cwd=root, env=env)
            (root / "runtime" / "tunnel-url.txt").unlink(missing_ok=True)
            return 0
        if args.command == "status":
            _run_docker(use_sudo, ["compose", "--profile", "temp-tunnel", "ps", "-a"], cwd=root, env=env)
            list_assets(root)
            url = _read_tunnel_url(root)
            if url is not None:
                print(f"Temporary public URL: {url}")
                print(f"Admin URL: {url}/admin/")
            return 0
        if args.command == "logs":
            cmd = ["compose", "--profile", "temp-tunnel", "logs"]
            if args.follow:
                cmd.append("--follow")
            if args.service:
                cmd.append(args.service)
            _run_docker(use_sudo, cmd, cwd=root, env=env)
            return 0
        raise ControlError(f"Unknown command: {args.command}")
    except KeyboardInterrupt:
        print("npps4-ctl: interrupted", file=sys.stderr)
        return 130
    except (ControlError, OSError, ValueError, RuntimeError, zipfile.BadZipFile, sqlite3.Error, zlib.error) as error:
        print(f"npps4-ctl: {error}", file=sys.stderr)
        return 1


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
