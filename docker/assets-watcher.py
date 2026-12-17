"""Install verified static resource releases and notify the server."""

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import tempfile
import time
import urllib.parse
import zipfile
import zlib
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
            or ("size" in module and (type(module["size"]) is not int or module["size"] < 0))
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


# The table set and column order are fixed by the 59.4 items/global/schema.sql.
ITEM_TABLE_COLUMNS = {
    "award_m": (
        "award_id",
        "name",
        "name_en",
        "description",
        "description_en",
        "img_asset",
        "img_asset_en",
        "sort",
        "di_asset_display_flag",
        "release_tag",
        "_encryption_release_id",
    ),
    "background_flash_m": (
        "background_flash_param_id",
        "flash_asset",
        "movie_name",
        "start_frame",
        "release_tag",
        "_encryption_release_id",
    ),
    "background_m": (
        "background_id",
        "name",
        "name_en",
        "description",
        "description_en",
        "img_asset",
        "thumbnail_asset",
        "sort",
        "background_shader_param_id",
        "background_flash_param_id",
        "release_tag",
        "_encryption_release_id",
    ),
    "background_shader_param_m": (
        "background_shader_param_id",
        "type_id",
        "params",
        "release_tag",
        "_encryption_release_id",
    ),
    "buff_item_m": ("item_id", "buff_type", "buff_logic", "buff_amount", "limit_logic", "limit_amount", "event_id"),
    "buff_item_use_limit_time_m": ("buff_item_use_limit_time_id", "start_time", "end_time"),
    "change_delegate_item_amount_m": ("unit_rarity", "item_rarity", "amount", "cost_game_coin_amount"),
    "change_delegate_item_m": ("item_id", "unit_type_id", "rarity"),
    "item_exchange_m": ("item_id", "next_item_id", "amount", "game_coin_amount"),
    "item_expire_m": ("add_type", "item_id", "expire_date"),
    "kg_item_m": (
        "item_id",
        "item_tab_id",
        "name",
        "name_en",
        "item_category_id",
        "item_sub_category_id",
        "effect_value",
        "image_asset",
        "image_asset_en",
        "icon_image_asset",
        "icon_image_asset_en",
        "description",
        "description_en",
        "rank",
        "enhancement_exp_id",
        "enhancement_pattern_id",
        "merchandise_group_id",
        "merchandise_flag",
        "release_tag",
        "_encryption_release_id",
    ),
    "live_notes_icon_asset_m": (
        "live_notes_icon_id",
        "tap_type",
        "attribute_id",
        "icon_asset",
        "release_tag",
        "_encryption_release_id",
    ),
    "live_notes_icon_m": ("live_notes_icon_id", "name", "name_en", "sort", "release_tag", "_encryption_release_id"),
    "live_se_group_m": ("live_se_id", "live_se_asset_type", "se_asset", "release_tag", "_encryption_release_id"),
    "live_se_m": ("live_se_id", "name", "name_en", "description", "description_en", "sort"),
    "lottery_ticket_item_m": ("item_id", "lottery_ticket_id"),
    "memories_m": (
        "memories_id",
        "img_asset",
        "background_shader_param_id",
        "background_flash_param_id",
        "release_tag",
        "_encryption_release_id",
    ),
    "recovery_item_m": (
        "recovery_item_id",
        "name",
        "name_en",
        "recovery_type",
        "recovery_value",
        "small_asset",
        "small_asset_en",
        "middle_asset",
        "middle_asset_en",
        "large_asset",
        "large_asset_en",
        "description",
        "description_en",
        "release_tag",
        "_encryption_release_id",
    ),
    "unit_enhance_item_m": ("item_id", "unit_id", "rarity", "enhance_type", "enhance_amount"),
    "unit_reinforce_item_m": ("item_id", "reinforce_type", "addition_value", "event_id"),
    "unit_reinforce_item_target_unit_m": ("item_id", "unit_id"),
    "user_rank_up_item_m": ("item_id", "use_limit_rank", "use_limit_rank_min"),
}


def _item_file(directory: Path, relative: str) -> Path:
    """Resolve a required bundle file without traversal or symlinks."""
    if (
        not isinstance(relative, str)
        or not relative
        or any(part in ("", ".", "..") for part in relative.split("/"))
        or any(ord(character) < 32 or ord(character) == 127 or character in "\\:" for character in relative)
    ):
        raise ValueError("Unsafe item bundle path")
    path = directory
    if path.is_symlink():
        raise ValueError("Unsafe item bundle directory")
    for part in relative.split("/"):
        path = path / part
        if path.is_symlink():
            raise ValueError("Unsafe item bundle symlink")
    if not path.is_file():
        raise ValueError("Missing required item artifact: " + relative)
    return path


def _validate_item_documents(connection: sqlite3.Connection, documents: dict) -> set[str]:
    """Match metadata counts, identities and rows to both master tables."""
    overrides: set[str] = set()
    for kind, table, key in (("general", "kg_item_m", "item_id"), ("recovery", "recovery_item_m", "recovery_item_id")):
        cursor = connection.execute(f'SELECT * FROM "{table}"')
        columns = [column[0] for column in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        identities = {row[key] for row in rows}
        if (
            not rows
            or len(identities) != len(rows)
            or any(type(identity) is not int or identity <= 0 for identity in identities)
        ):
            raise ValueError("Empty or invalid item master identities: " + kind)
        declared = documents[kind]
        if set(declared) != {str(identity) for identity in identities}:
            raise ValueError("Item catalog counts or identities differ from database: " + kind)
        for row in rows:
            document = declared[str(row[key])]
            if (
                not isinstance(document, dict)
                or document.get("item") != row
                or document.get("origin") not in ("official", "custom")
                or type(document.get("archived")) is not bool
                or not isinstance(document.get("asset_overrides"), dict)
            ):
                raise ValueError("Item metadata row differs from database")
            if (
                kind == "general"
                and row[key] in (2, 3, 4)
                and (row["item_category_id"] != row[key] or document["origin"] != "official" or document["archived"])
            ):
                raise ValueError("Invalid protected currency metadata or category")
            for virtual, filename in document["asset_overrides"].items():
                icons = {
                    value.removeprefix("external/")
                    for field, value in row.items()
                    if field.endswith(("_asset", "_asset_en")) and isinstance(value, str)
                }
                if virtual not in icons or not isinstance(filename, str) or not filename.endswith(".png"):
                    raise ValueError("Invalid item metadata asset override")
                overrides.add(virtual)
        if kind == "general" and not {2, 3, 4} <= identities:
            raise ValueError("Item catalog is missing protected currencies")
    return overrides


def _validate_item_database(database: Path, documents: dict) -> set[str]:
    """Check the complete 59.4 schema and its metadata-backed master rows."""
    with contextlib.closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Item database integrity check failed")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables != set(ITEM_TABLE_COLUMNS):
            raise ValueError("Item database must contain the complete 22-table schema")
        for table, expected in ITEM_TABLE_COLUMNS.items():
            columns = tuple(row[1] for row in connection.execute(f'PRAGMA table_info("{table}")'))
            if columns != expected:
                raise ValueError("Incomplete item table columns: " + table)
        return _validate_item_documents(connection, documents)


def _verify_item_zip(package: Path, expected: dict[str, dict]) -> None:
    """Verify exact member identities, lengths, CRCs and payload hashes."""
    with zipfile.ZipFile(package) as archive:
        members = archive.infolist()
        if len(members) != len(expected) or {member.filename for member in members} != set(expected):
            raise ValueError("Item client package members differ from manifest")
        for member in members:
            record = expected[member.filename]
            if member.is_dir() or member.file_size != record["size"]:
                raise ValueError("Invalid item client package member size")
            with archive.open(member) as payload:
                checksum = hashlib.sha256()
                while content := payload.read(64 * 1024):
                    checksum.update(content)
                if checksum.hexdigest() != record["sha256"]:
                    raise ValueError("Item client package payload differs from manifest")


def _validate_item_assets(directory: Path, declared: set[str]) -> None:
    """Require valid blobs and a matching icon update ZIP for every override."""
    value = json.loads(_item_file(directory, "assets_manifest.json").read_bytes())
    if not isinstance(value, dict) or set(value) != {"assets"} or not isinstance(value["assets"], dict):
        raise ValueError("Invalid item assets manifest")
    assets = value["assets"]
    if set(assets) != declared:
        raise ValueError("Item asset manifest differs from metadata overrides")
    for virtual, record in assets.items():
        if (
            not isinstance(virtual, str)
            or not virtual.startswith(("assets/", "en/assets/"))
            or not virtual.endswith(".png")
            or not isinstance(record, dict)
            or set(record) != {"path", "size", "md5", "sha256"}
            or type(record["size"]) is not int
            or record["size"] <= 0
            or not isinstance(record["path"], str)
            or not record["path"].startswith("assets/")
            or not record["path"].endswith(".png")
            or not isinstance(record["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", record["sha256"]) is None
            or not isinstance(record["md5"], str)
            or re.fullmatch(r"[0-9a-f]{32}", record["md5"]) is None
        ):
            raise ValueError("Invalid item asset manifest record")
        # Validate the virtual ZIP path with the same portable-path rules.
        if any(part in ("", ".", "..") for part in virtual.split("/")) or any(
            ord(character) < 32 or ord(character) == 127 or character in "\\:" for character in virtual
        ):
            raise ValueError("Unsafe item virtual path")
        path = _item_file(directory, record["path"])
        if path.stat().st_size != record["size"]:
            raise ValueError("Item asset blob size differs from manifest")
        with path.open("rb") as stream:
            if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                raise ValueError("Item asset blob is not PNG")
            stream.seek(0)
            sha256, md5 = hashlib.sha256(), hashlib.md5()
            while content := stream.read(64 * 1024):
                sha256.update(content)
                md5.update(content)
        if sha256.hexdigest() != record["sha256"] or md5.hexdigest() != record["md5"]:
            raise ValueError("Item asset blob checksum differs from manifest")
    if assets:
        canonical = (json.dumps(assets, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()
        digest = hashlib.sha256(canonical).hexdigest()[:8]
        package = _item_file(directory, f"client/update/item_assets_{digest}.zip")
        _verify_item_zip(package, assets)


def _validate_item_files(database: Path, metadata: Path, package: Path, digest: str) -> None:
    """Verify item metadata, SQLite integrity and the matching client payload."""
    value = json.loads(metadata.read_bytes())
    if (
        not isinstance(value, dict)
        or type(value.get("schema_version")) is not int
        or value["schema_version"] != 1
        or value.get("base_client_version") != "59.4"
        or not isinstance(value.get("revision"), str)
        or not isinstance(value.get("built_at"), str)
        or not isinstance(value.get("documents"), dict)
        or set(value["documents"]) != {"general", "recovery"}
        or any(not isinstance(value["documents"].get(kind), dict) for kind in ("general", "recovery"))
    ):
        raise ValueError("Invalid item catalog metadata")
    directory = database.parent
    declared = _validate_item_database(database, value["documents"])
    _verify_item_zip(package, {"db/item/item.db_": {"size": database.stat().st_size, "sha256": digest}})
    _validate_item_assets(directory, declared)


def validate_item_bundle(directory: Path) -> None:
    """Fail before publication if a required item artifact is invalid."""
    try:
        database = directory / "item.db_"
        metadata = directory / "catalog_meta.json"
        with database.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        package = directory / "client" / "update" / f"item_db_{digest[:8]}.zip"
        for path in (database, metadata, package):
            if not path.is_file() or any(
                part.is_symlink() for part in (path, *path.parents) if part.is_relative_to(directory)
            ):
                raise ValueError("Missing or unsafe required item artifact")
        _validate_item_files(database, metadata, package, digest)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, zipfile.BadZipFile, zlib.error) as error:
        raise InvalidRelease("Invalid items bundle: " + str(error)) from error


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
    previous = installed_modules.get(name, {})
    if (
        previous.get("sha256") == module["sha256"]
        and "size" in previous
        and "size" in module
        and previous["size"] != module["size"]
    ):
        raise InvalidRelease(f"Size mismatch for {name}")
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
    if "size" in module and bundle.stat().st_size != module["size"]:
        raise InvalidRelease(f"Size mismatch for {name}")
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


def event_status(root: Path, state: str, revision: str) -> None:
    staged = root / ".event-status.tmp"
    staged.write_text(json.dumps(dict(state=state, revision=revision)))
    staged.replace(root / "event-status.json")


def validate_events(directory: Path) -> None:
    try:
        schedule = json.loads((directory / "schedule.json").read_bytes())
        installed = json.loads((directory / "installed.json").read_bytes())
        expected = {
            f"definitions/{key}/runtime.json": item
            for key, item in installed["entries"].items()
            if item["state"] == "published"
        }
        if schedule["schema_version"] != 1 or len(expected) != len(schedule["events"]):
            raise ValueError("inconsistent schedule")
        for entry in schedule["events"]:
            name = entry["path"]
            if not re.fullmatch("definitions/[a-f0-9]{32}/runtime[.]json", name):
                raise ValueError("unsafe event path")
            item = expected.pop(name)
            source = directory / name
            data = json.loads(source.read_bytes())
            if (
                data["event_id"] != item["event_id"]
                or data["instance_key"] != source.parent.name
                or entry["event_type"] != item["kind"]
            ):
                raise ValueError("event identity mismatch")
            if (
                entry["event_type"] != "challenge_festival"
                and data["rule_preset"] != "rules.json"
            ):
                raise ValueError("unsafe preset path")
            json.loads((source.parent / "rules.json").read_bytes())
            binding = entry["download"]
            path = binding["zip_path"]
            if not re.fullmatch(
                "(event-home|score-match)/releases/[a-f0-9]{32}/package[.]zip", path
            ):
                raise ValueError("invalid client package path")
            with (directory / "client" / path).open("rb") as package:
                if (
                    hashlib.file_digest(package, "sha256").hexdigest()
                    != binding["zip_sha256"]
                ):
                    raise ValueError("invalid client package")
    except (ValueError, TypeError, KeyError, OSError) as error:
        raise InvalidRelease(f"Invalid event bundle: {error}") from error


def healthy(revision: str) -> bool:
    import urllib.request

    url = os.environ["EVENT_HEALTH_URL"]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(30):
        try:
            with opener.open(url, timeout=2) as response:
                if json.load(response).get("revision") == revision:
                    return True
        except (OSError, ValueError):
            pass
        time.sleep(2)
    return False


def finish_update(root, revision, active, restart_token):
    if healthy(revision):
        event_status(root, "active", revision)
        return True
    if active is not None:
        replace_link(root / "current", Path("releases") / active.name)
        signal_release(restart_token, active.name)
        state = "rolled_back" if healthy(active.name) else "failed"
    else:
        (root / "current").unlink(missing_ok=True)
        signal_release(restart_token, "empty")
        state = "rolled_back" if healthy("empty") else "failed"
    event_status(root, state, revision)
    return False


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
                status_path = root / "event-status.json"
                if os.environ.get("EVENT_HEALTH_URL") and status_path.is_file():
                    status = json.loads(status_path.read_bytes())
                    if status["state"] == "checking":
                        if status["revision"] == active.name:
                            finish_update(
                                root,
                                active.name,
                                release_link(active / ".previous-1", releases),
                                restart_token,
                            )
                            return
                        event_status(root, "rolled_back", status["revision"])

    with tempfile.TemporaryDirectory(prefix=".stage-", dir=releases) as temporary:
        scratch = Path(temporary)
        manifest_file = scratch / "manifest.json"
        fetch_release = release_fetcher(manifest_url, token, scratch)
        fetch_release(manifest_url, manifest_file)
        manifest = parse_manifest(manifest_file)
        revision = manifest["revision"]
        status_path = root / "event-status.json"
        status = json.loads(status_path.read_bytes()) if status_path.is_file() else {}
        if status.get("revision") == revision and status["state"] in (
            "failed",
            "rolled_back",
        ):
            return
        if (
            installed
            and "events" in installed["modules"]
            and "events" not in manifest["modules"]
        ):
            raise InvalidRelease("Missing event module")
        if (
            installed
            and "events" in manifest["modules"]
            and installed["modules"].keys() == manifest["modules"].keys()
            and all(
                module.get("content_hash")
                and module["content_hash"]
                == installed["modules"][name].get("content_hash")
                for name, module in manifest["modules"].items()
            )
        ):
            return
        if revision == installed.get("revision"):
            return

        previous = release_link(active / ".previous-1", releases) if active else None
        release = releases / revision
        if release == active:
            raise InvalidRelease("Release revision conflicts with current directory")
        if release == previous:
            if parse_manifest(release / "manifest.json") != manifest:
                raise InvalidRelease("Release revision conflicts with retained history")
            if "items" in manifest["modules"]:
                validate_item_bundle(release / "items")
            # Keep the retained tree accessible during rollback.
            previous = (
                release_link(active / ".previous-2", releases) if active else None
            )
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
            if "items" in manifest["modules"]:
                validate_item_bundle(stage / "items")
            shutil.copyfile(manifest_file, stage / "manifest.json")
            if release.exists() or release.is_symlink():
                remove_release(release)
            link_history(stage, active, previous)
            stage.rename(release)

        monitor = "events" in manifest["modules"] and os.environ.get("EVENT_HEALTH_URL")
        if "events" in manifest["modules"]:
            validate_events(release / "events")
        if monitor:
            event_status(root, "checking", revision)
        replace_link(current, Path("releases") / revision)
        signal_release(restart_token, revision)
        if monitor and not finish_update(root, revision, active, restart_token):
            raise InvalidRelease("Startup check failed")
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
