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
from typing import TypeGuard

_PATH_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GITHUB_DOWNLOAD = re.compile(r"/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/download/([^/]+)/([^/]+)")
_UNIT_SCHEMA_SHA256 = "6eb3ce181cd2e98505b1b3fbe76eca188d1dfceea6daea96bb0bc65ba4b19add"
_UNIT_CATALOG_COLUMNS = {
    "units": (
        "unit_id", "unit_number", "rarity", "color", "kind", "unit_type_id", "name", "title", "skill_id",
        "leader_type", "is_custom", "unit_level_limit_id", "search_text", "card_json", "override_json", "native_json",
    ),
    "unit_limit_curves": ("unit_id", "unit_level_limit_id"),
    "unit_tags": ("unit_id", "tag_id"),
    "unit_albums": ("unit_id", "album_id"),
    "catalog_documents": ("name", "document_json"),
}
_UNIT_CATALOG_INDEXES = {
    "units_number", "units_facets", "units_person", "units_name", "unit_limit_curves_id", "unit_tags_tag", "unit_albums_album",
}
_UNIT_CATALOG_DOCUMENTS = {
    "aliases", "centers", "custom-rules", "editor-rules", "en", "growth", "limitGrowth", "people",
    "relationships", "series", "skillLevels", "tags", "zh",
}
_UNIT_CATALOG_CARD_COLUMNS = {
    "unit_number": "no", "rarity": "rarity", "color": "color", "kind": "kind", "unit_type_id": "who",
    "name": "name", "title": "title", "skill_id": "sid", "leader_type": "lead",
}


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
    artifact_names: set[str] = set()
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
        artifacts = [module]
        shards = module.get("shards", [])
        if not isinstance(shards, list) or (shards and name != "previews"):
            raise InvalidRelease("Invalid release shards")
        for number, shard in enumerate(shards, 1):
            if (
                not isinstance(shard, dict)
                or shard.get("bundle") != f"previews-shard-{number:03d}.zip"
                or not isinstance(shard.get("sha256"), str)
                or not _SHA256.fullmatch(shard["sha256"])
                or type(shard.get("size")) is not int
                or shard["size"] < 0
                or ("url" in shard and not isinstance(shard["url"], str))
            ):
                raise InvalidRelease("Invalid preview shard")
            artifacts.append(shard)
        for artifact in artifacts:
            if artifact["bundle"] in artifact_names:
                raise InvalidRelease("Duplicate release artifact")
            artifact_names.add(artifact["bundle"])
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


def extract_bundle(bundle: Path, destination: Path, *, merge: bool = False) -> set[str]:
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

        destination.mkdir(exist_ok=merge)
        for member in archive.infolist():
            path = destination.joinpath(*member.filename.split("/"))
            if path.exists() or path.is_symlink():
                raise InvalidRelease("Duplicate ZIP member across bundles")
            if member.is_dir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, path.open("xb") as target:
                    shutil.copyfileobj(source, target)
        return names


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


def _validate_item_assets(directory: Path, declared: set[str], *, module: str = "item") -> None:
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
            or (module == "unit" and record["path"] != f"assets/{record['sha256']}.png")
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
        package = _item_file(directory, f"client/update/{module}_assets_{digest}.zip")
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


def _read_database(path: Path) -> sqlite3.Connection:
    """Open a required SQLite database read-only and check its integrity."""
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
    except Exception:
        connection.close()
        raise
    return connection


def _file_record(path: Path) -> dict:
    with path.open("rb") as stream:
        return {"size": path.stat().st_size, "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def _invalid_catalog_constant(value: str) -> None:
    raise ValueError("Invalid JSON constant: " + value)


def _unit_catalog_json(value: object) -> object:
    if not isinstance(value, str):
        raise TypeError("Invalid unit catalog JSON")
    return json.loads(value, parse_constant=_invalid_catalog_constant)


def _unit_catalog_records(directory: Path, metadata: dict) -> tuple[set[str], list[dict]]:
    """Cross-check the native rows, indexed units and all limit mappings."""
    native_path = _item_file(directory, "unit.db_")
    catalog_path = _item_file(directory, "unit_catalog.sqlite")
    with contextlib.closing(_read_database(native_path)) as native, contextlib.closing(
        _read_database(catalog_path)
    ) as catalog:
        native.row_factory = sqlite3.Row
        schema = [tuple(row) for row in native.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE type IN ('table', 'index') ORDER BY type, name"
        )]
        schema_bytes = json.dumps(schema, ensure_ascii=False, separators=(",", ":")).encode()
        if hashlib.sha256(schema_bytes).hexdigest() != _UNIT_SCHEMA_SHA256:
            raise ValueError("Incomplete native unit schema")
        catalog_tables = {row[0] for row in catalog.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        catalog_indexes = {row[0] for row in catalog.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        if catalog_tables != set(_UNIT_CATALOG_COLUMNS) or not _UNIT_CATALOG_INDEXES <= catalog_indexes:
            raise ValueError("Incomplete unit catalog schema")
        for table, columns in _UNIT_CATALOG_COLUMNS.items():
            if tuple(row[1] for row in catalog.execute(f'PRAGMA table_info("{table}")')) != columns:
                raise ValueError("Invalid unit catalog columns: " + table)
        documents = {}
        for name, value in catalog.execute("SELECT name, document_json FROM catalog_documents"):
            if not isinstance(name, str) or not name or name in documents:
                raise ValueError("Invalid unit catalog document name")
            documents[name] = _unit_catalog_json(value)
        if not _UNIT_CATALOG_DOCUMENTS <= documents.keys() or any(
            not isinstance(documents[name], dict) for name in _UNIT_CATALOG_DOCUMENTS
        ):
            raise ValueError("Incomplete or invalid unit catalog documents")
        native_rows = {row["unit_id"]: dict(row) for row in native.execute("SELECT * FROM unit_m")}
        limit_ids = {row[0] for row in native.execute("SELECT unit_level_limit_id FROM unit_level_limit_m")}
        patterns = {
            identity: (count, first, last)
            for identity, count, first, last in native.execute(
                "SELECT unit_level_limit_id, count(DISTINCT unit_level), min(unit_level), max(unit_level) "
                "FROM unit_level_limit_pattern_m GROUP BY unit_level_limit_id"
            )
        }
        rows = catalog.execute("SELECT * FROM units").fetchall()
        if not rows or len(rows) != len(native_rows) or set(native_rows) != {row[0] for row in rows}:
            raise ValueError("Unit catalog identities differ from native database")
        mapping_rows = catalog.execute("SELECT unit_id, unit_level_limit_id FROM unit_limit_curves").fetchall()
        mappings = dict(mapping_rows)
        declared_mappings = metadata.get("unit_level_limit_ids")
        if (
            len(mapping_rows) != len(mappings)
            or not isinstance(declared_mappings, dict)
            or declared_mappings != {str(identity): curve for identity, curve in mappings.items()}
            or any(
                type(curve) is not int
                or curve <= 0
                or curve not in limit_ids
                or patterns.get(curve) != (401, 100, 500)
                for curve in mappings.values()
            )
        ):
            raise ValueError("Invalid unit limit curve mappings")
        asset_paths: set[str] = set()
        custom_cards = []
        mapped_units = set()
        expected_relations = {"unit_tags": set(), "unit_albums": set()}
        for values in rows:
            row = dict(zip(_UNIT_CATALOG_COLUMNS["units"], values, strict=True))
            identity, is_custom, curve = row["unit_id"], row["is_custom"], row["unit_level_limit_id"]
            if curve is not None:
                mapped_units.add(identity)
            card, override, stored_native = map(_unit_catalog_json, (row["card_json"], row["override_json"], row["native_json"]))
            if (
                type(identity) is not int
                or type(is_custom) is not int
                or is_custom not in (0, 1)
                or bool(is_custom) != (identity >= 1000001)
                or not isinstance(card, dict)
                or type(card.get("id")) is not int
                or card.get("id") != identity
                or not isinstance(override, dict)
                or stored_native != native_rows[identity]
                or curve != mappings.get(identity)
                or not isinstance(row["search_text"], str)
                or any(column not in card or row[name] != card[column] for name, column in _UNIT_CATALOG_CARD_COLUMNS.items())
            ):
                raise ValueError("Unit catalog row differs from native database or mappings")
            for table, field, document in (("unit_tags", "tag", "tags"), ("unit_albums", "album", "series")):
                relations = card.get(field)
                if not isinstance(relations, list) or any(
                    type(value) is not int or str(value) not in documents[document] for value in relations
                ):
                    raise ValueError("Invalid unit catalog " + field + " references")
                expected_relations[table].update((identity, value) for value in relations)
            overrides = override.get("asset_overrides", {})
            if not isinstance(overrides, dict):
                raise TypeError("Invalid unit asset overrides")
            asset_paths.update(overrides)
            if is_custom:
                art = override.get("art")
                if not isinstance(art, dict) or set(art) not in ({"main"}, {"main", "awakened"}):
                    raise ValueError("Invalid custom unit art")
                asset_paths.update(f"assets/image/units/custom/{identity}/{slot}.png" for slot in art)
                unit = native_rows[identity]
                for rank, prefix in ((1, "normal"), (2, "rank_max")):
                    custom_cards.append(
                        {
                            "unit_id": identity,
                            "rank": rank,
                            "card_id": unit[f"{prefix}_card_id"],
                            "unit_navi_asset_id": unit[f"{prefix}_unit_navi_asset_id"],
                            "asset": unit[f"{prefix}_icon_asset"],
                        }
                    )
        if set(mappings) != mapped_units:
            raise ValueError("Unit catalog has incomplete limit mappings")
        for table, expected in expected_relations.items():
            relations = catalog.execute(f"SELECT * FROM {table}").fetchall()
            if len(relations) != len(set(relations)) or set(relations) != expected:
                raise ValueError("Invalid unit catalog relationship table: " + table)
    return asset_paths, custom_cards


def validate_unit_bundle(directory: Path) -> None:
    """Validate native and admin catalogs, client packages and custom artwork."""
    try:
        metadata = json.loads(_item_file(directory, "catalog_meta.json").read_bytes())
        if (
            not isinstance(metadata, dict)
            or type(metadata.get("schema_version")) is not int
            or metadata["schema_version"] != 1
            or metadata.get("base_client_version") != "59.4"
            or not isinstance(metadata.get("revision"), str)
            or not isinstance(metadata.get("built_at"), str)
        ):
            raise ValueError("Invalid unit catalog metadata")
        assets, custom_cards = _unit_catalog_records(directory, metadata)
        _validate_item_assets(directory, assets, module="unit")
        update = directory / "client/update"
        packages = list(update.glob("unit_db_*.zip"))
        if len(packages) != 1:
            raise ValueError("Expected one unit database package")
        package = _item_file(directory, packages[0].relative_to(directory).as_posix())
        if package.name != f"unit_db_{_file_record(package)['sha256'][:8]}.zip":
            raise ValueError("Unit database package checksum differs from its name")
        expected = {"db/unit/unit.db_": _file_record(_item_file(directory, "unit.db_"))}
        sidecar = directory / "custom_card_art.json"
        if custom_cards:
            sidecar = _item_file(directory, "custom_card_art.json")
            document = json.loads(sidecar.read_bytes())
            if (
                not isinstance(document, dict)
                or document.get("schema_version") != 1
                or document.get("base_client_version") != "59.4"
                or document.get("cards") != sorted(custom_cards, key=lambda card: (card["unit_id"], card["rank"]))
            ):
                raise ValueError("Custom card art does not match native units")
            expected["db/unit/custom_card_art.json"] = _file_record(sidecar)
        elif sidecar.exists() or sidecar.is_symlink():
            raise ValueError("Unexpected custom card art sidecar")
        _verify_item_zip(package, expected)
        asset_packages = list(update.glob("unit_assets_*.zip"))
        if len(asset_packages) != bool(assets):
            raise ValueError("Unexpected unit asset packages")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, sqlite3.Error, zipfile.BadZipFile, zlib.error) as error:
        raise InvalidRelease("Invalid units bundle: " + str(error)) from error


def _safe_relative_path(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and bool(value)
        and all(part not in ("", ".", "..") for part in value.split("/"))
        and not any(ord(character) < 32 or ord(character) == 127 or character in "\\:" for character in value)
    )


def validate_preview_bundle(directory: Path, module: dict) -> dict:
    """Validate the merged preview index, image content and shard coverage."""
    try:
        configuration = json.loads(_item_file(directory, "module.json").read_bytes())
        index = json.loads(_item_file(directory, "manifest.json").read_bytes())
        if (
            not isinstance(configuration, dict)
            or configuration.get("schema_version") != 1
            or configuration.get("module") != "previews"
            or configuration.get("base_client_version") != "59.4"
            or not isinstance(index, dict)
            or type(index.get("schema_version")) is not int
            or index["schema_version"] not in (1, 2)
            or index.get("variant_schema_version") not in (None, 2)
            or not isinstance(index.get("items"), dict)
        ):
            raise ValueError("Invalid preview index")
        referenced: set[str] = set()
        checked: dict[str, dict] = {}
        for virtual, entry in index["items"].items():
            if (
                not _safe_relative_path(virtual)
                or not virtual.startswith(("assets/image/", "en/assets/image/", "units/official/", "units/custom/", "events/definitions/", "frames/"))
                or not isinstance(entry, dict)
            ):
                raise ValueError("Invalid preview virtual path or entry")
            variants = entry.get("variants")
            if variants is None:
                if index["schema_version"] != 1 or index.get("variant_schema_version") is not None:
                    raise ValueError("Missing preview variants")
                variants = {"default": entry}
            elif not isinstance(variants, dict) or set(variants) != {"thumb", "medium", "full"}:
                raise ValueError("Invalid preview variants")
            else:
                full = variants["full"]
                if not isinstance(full, dict) or any(entry.get(key) != full.get(key) for key in ("file", "sha256", "size", "content_type", "width", "height")):
                    raise ValueError("Preview default differs from full variant")
            for tier, image in variants.items():
                if not isinstance(image, dict):
                    raise TypeError("Invalid preview image")
                filename, digest, size = image.get("file"), image.get("sha256"), image.get("size")
                if (
                    not _safe_relative_path(filename)
                    or not filename.startswith("images/")
                    or not isinstance(digest, str)
                    or not _SHA256.fullmatch(digest)
                    or type(size) is not int
                    or size <= 0
                ):
                    raise ValueError("Invalid preview image reference")
                if tier != "default" and (
                    filename != f"images/{digest[:2]}/{digest}.webp"
                    or image.get("content_type") != "image/webp"
                    or type(image.get("width")) is not int
                    or type(image.get("height")) is not int
                    or min(image["width"], image["height"]) <= 0
                    or (tier in ("thumb", "medium") and max(image["width"], image["height"]) > {"thumb": 200, "medium": 512}[tier])
                ):
                    raise ValueError("Invalid preview variant metadata")
                record = {key: image.get(key) for key in ("sha256", "size", "content_type", "width", "height")}
                if filename in checked and checked[filename] != record:
                    raise ValueError("Conflicting preview image metadata")
                if filename not in checked:
                    path = _item_file(directory, filename)
                    if _file_record(path) != {"size": size, "sha256": digest}:
                        raise ValueError("Preview image checksum or size mismatch")
                    with path.open("rb") as stream:
                        header = stream.read(12)
                    content_type = (
                        "image/webp" if header[:4] == b"RIFF" and header[8:12] == b"WEBP"
                        else "image/png" if header.startswith(b"\x89PNG\r\n\x1a\n")
                        else "image/jpeg" if header.startswith(b"\xff\xd8\xff")
                        else None
                    )
                    if content_type is None or content_type != image.get("content_type"):
                        raise ValueError("Invalid preview image type")
                    checked[filename] = record
                referenced.add(filename)
        shards = index.get("shards", [])
        if not isinstance(shards, list) or len(shards) != len(module.get("shards", [])):
            raise ValueError("Preview shards differ from release manifest")
        shard_files: set[str] = set()
        for shard, artifact in zip(shards, module.get("shards", []), strict=True):
            if (
                not isinstance(shard, dict)
                or any(shard.get(key) != artifact.get(key) for key in ("bundle", "sha256", "size"))
                or not isinstance(shard.get("files"), list)
                or not all(_safe_relative_path(path) and path.startswith("images/") for path in shard["files"])
                or shard["files"] != sorted(set(shard["files"]))
                or shard_files.intersection(shard["files"])
            ):
                raise ValueError("Invalid preview shard index")
            shard_files.update(shard["files"])
        if shards:
            maximum = index.get("max_shard_bytes")
            if type(maximum) is not int or maximum <= 0 or any(shard["size"] > maximum for shard in shards) or shard_files != referenced:
                raise ValueError("Incomplete preview shard coverage")
        return index["items"]
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        raise InvalidRelease("Invalid previews bundle: " + str(error)) from error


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
        and previous.get("shards", []) == module.get("shards", [])
        and (active / name).is_dir()
        and not (active / name).is_symlink()
    ):
        shutil.copytree(active / name, destination, copy_function=link_or_copy, symlinks=True)
        return

    for number, artifact in enumerate((module, *module.get("shards", []))):
        url = urllib.parse.urljoin(manifest_url, artifact.get("url") or artifact["bundle"])
        bundle = scratch / "module.zip"
        fetch_release(url, bundle)
        if "size" in artifact and bundle.stat().st_size != artifact["size"]:
            raise InvalidRelease(f"Size mismatch for {artifact['bundle']}")
        with bundle.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != artifact["sha256"]:
                raise InvalidRelease(f"SHA-256 mismatch for {artifact['bundle']}")
        members = extract_bundle(bundle, destination, merge=number > 0)
        if number:
            try:
                index = json.loads((destination / "manifest.json").read_bytes())
                shards = index["shards"]
                indexed_files = shards[number - 1]["files"]
            except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
                raise InvalidRelease("Invalid preview shard index") from error
            if sorted(members) != indexed_files:
                raise InvalidRelease("Preview shard members differ from index")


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
    staged.write_text(json.dumps({"state": state, "revision": revision}))
    staged.replace(root / "event-status.json")


def validate_events(directory: Path) -> None:
    try:
        schedule = json.loads((directory / "schedule.json").read_bytes())
        installed = json.loads((directory / "installed.json").read_bytes())
        for filename in ("event_home.json", "event_presentation.json", "score_match_presentation.json"):
            json.loads(_item_file(directory, filename).read_bytes())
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
            for relative in ("rules.json", "assets/banner.png", "assets/background.png"):
                artifact = _item_file(directory, f"definitions/{source.parent.name}/{relative}")
                if _file_record(artifact)["sha256"] != item["hashes"][relative]:
                    raise ValueError("event snapshot differs from installed revision")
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


def _event_catalog_references(directory: Path) -> list[dict]:
    """Validate saved event records separately from their pinned runtime files."""
    path = _item_file(directory, "event_catalog.sqlite")
    installed = json.loads(_item_file(directory, "installed.json").read_bytes())["entries"]
    events = []
    with contextlib.closing(_read_database(path)) as database:
        meta = dict(database.execute("SELECT key, value FROM catalog_meta"))
        if meta.get("schema_version") != "1" or meta.get("base_client_version") != "59.4":
            raise ValueError("Invalid event catalog metadata")
        for template, builtin in database.execute("SELECT template_json, builtin_json FROM templates"):
            json.loads(template)
            if builtin is not None:
                json.loads(builtin)
        for value, in database.execute("SELECT preset_json FROM presets"):
            json.loads(value)
        for value, in database.execute("SELECT reference_json FROM reward_references"):
            json.loads(value)
        if database.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("Invalid event catalog foreign keys")
        records = database.execute(
            "SELECT event_id, k, asset_hashes, summary_json, state, published_event_id, "
            "published_revision, published_saved_revision, publication_json FROM events"
        ).fetchall()
        details = {
            identity: (json.loads(songs), json.loads(rewards), json.loads(rules), json.loads(preset), json.loads(event))
            for identity, songs, rewards, rules, preset, event in database.execute(
                "SELECT event_id, songs_json, rewards_json, rules_json, preset_json, event_json FROM event_details"
            )
        }
        if not isinstance(installed, dict) or set(details) != {row[0] for row in records} or not set(installed) <= set(details):
            raise ValueError("Event details do not match saved definitions")
        assets: dict[str, dict] = {}
        for identity, role, path, digest, size, width, height in database.execute(
            "SELECT event_id, role, path, sha256, size, width, height FROM event_assets"
        ):
            if (
                identity not in details
                or role not in ("banner", "background")
                or path != f"events/definitions/{identity}/assets/{role}.png"
                or not isinstance(digest, str)
                or not _SHA256.fullmatch(digest)
                or type(size) is not int
                or size <= 0
                or (width, height) != (1380, 640)
            ):
                raise ValueError("Invalid saved event asset")
            assets.setdefault(identity, {})[role] = {"path": path, "sha256": digest, "size": size, "width": width, "height": height}
        for identity, kind, asset_hashes, summary_json, state, published_id, published_revision, published_saved_revision, publication_json in records:
            summary = json.loads(summary_json)
            songs, rewards, rules, preset, detail = details[identity]
            publication = installed.get(identity)
            if (
                not isinstance(identity, str)
                or not re.fullmatch(r"[a-f0-9]{32}", identity)
                or type(kind) is not int
                or kind not in range(6)
                or not isinstance(summary, dict)
                or summary != detail
                or summary.get("k") != kind
                or (publication is not None and not isinstance(publication, dict))
                or (json.loads(publication_json) if publication_json is not None else None) != publication
                or state != (publication.get("state") if publication else "unpublished")
                or published_id != (publication.get("event_id") if publication else None)
                or published_revision != (publication.get("revision") if publication else None)
                or published_saved_revision != (publication.get("saved_revision") if publication else None)
                or not isinstance(songs, list)
                or not isinstance(rewards, list)
                or not isinstance(rules, dict)
                or (preset is not None and not isinstance(preset, dict))
                or set(assets.get(identity, {})) != {"banner", "background"}
                or json.loads(asset_hashes) != assets[identity]
                or summary.get("art") != [assets[identity][role]["path"] for role in ("banner", "background")]
            ):
                raise ValueError("Invalid saved event record")
            events.append({"identity": identity, "kind": kind, "summary": summary, "songs": songs, "rewards": rewards, "assets": assets[identity]})
    return events


def _validate_event_references(event: dict, unit_ids: set[int] | None, item_ids: set[str] | None, songs: tuple[set[int], set[int]] | None, previews: dict | None) -> None:
    summary = event["summary"]
    focus, additional = summary.get("focus"), summary.get("additional", {})
    if not isinstance(focus, list) or not isinstance(additional, dict):
        raise TypeError("Invalid event member references")
    members = focus + list(additional.values())
    if any(type(identity) is not int or identity <= 0 for identity in members):
        raise ValueError("Invalid event member reference")
    if unit_ids is not None and not set(members) <= unit_ids:
        raise ValueError("Event references a missing unit")
    card_refs = {f"u{identity}" for identity in members}
    bindings = summary.get("prize_bindings", {})
    if not isinstance(bindings, dict):
        raise TypeError("Invalid event prize bindings")
    references = list(bindings.values())
    for row in event["rewards"]:
        if not isinstance(row, list) or len(row) != 5:
            raise ValueError("Invalid event reward")
        references.append(row[3])
    for reference in references:
        if type(reference) is int:
            continue
        if not isinstance(reference, str):
            raise TypeError("Invalid event reward reference")
        if reference.startswith("u"):
            if reference not in card_refs:
                raise ValueError("Event reward references an unselected unit")
        elif not re.fullmatch(r"(?:general|recovery):[1-9][0-9]*", reference) or (item_ids is not None and reference not in item_ids):
            raise ValueError("Event reward references a missing item")
    if songs is not None:
        tracks, settings = songs
        for selection in event["songs"]:
            reference = selection
            if event["kind"] in (1, 5):
                if not isinstance(selection, list) or len(selection) != 2:
                    raise ValueError("Invalid event song selection")
                reference = selection[1]
            if isinstance(reference, str) and re.fullmatch(r"t[1-9][0-9]*", reference):
                valid = int(reference[1:]) in tracks
            else:
                valid = type(reference) is int and reference in (settings if event["kind"] in (1, 5) else tracks)
            if not valid:
                raise ValueError("Event references a missing song")
    if previews is not None:
        for asset in event["assets"].values():
            preview = previews.get(asset["path"])
            if not isinstance(preview, dict) or (preview.get("width"), preview.get("height")) != (asset["width"], asset["height"]):
                raise ValueError("Event references a missing or incompatible preview")


def validate_release(directory: Path, modules: dict) -> None:
    """Validate all installed modules and their cross-module references."""
    try:
        previews = validate_preview_bundle(directory / "previews", modules["previews"]) if "previews" in modules else None
        unit_ids = None
        if "units" in modules:
            units = directory / "units"
            validate_unit_bundle(units)
            with contextlib.closing(_read_database(units / "unit_catalog.sqlite")) as database:
                unit_ids = {row[0] for row in database.execute("SELECT unit_id FROM units")}
            if previews is not None:
                assets = json.loads((units / "assets_manifest.json").read_bytes())["assets"]
                if not set(assets) <= previews.keys():
                    raise ValueError("Unit artwork references a missing preview")
        item_ids = None
        if "items" in modules:
            items = directory / "items"
            validate_item_bundle(items)
            documents = json.loads((items / "catalog_meta.json").read_bytes())["documents"]
            item_ids = {f"{kind}:{identity}" for kind, values in documents.items() for identity, document in values.items() if not document["archived"]}
        songs = None
        if "songs" in modules and "events" in modules:
            with contextlib.closing(_read_database(_item_file(directory / "songs", "live.db_"))) as database:
                songs = (
                    {row[0] for row in database.execute("SELECT live_track_id FROM live_track_m")},
                    {row[0] for row in database.execute("SELECT live_setting_id FROM live_setting_m")},
                )
        if "events" in modules:
            event_directory = directory / "events"
            validate_events(event_directory)
            for event in _event_catalog_references(event_directory):
                _validate_event_references(event, unit_ids, item_ids, songs, previews)
    except InvalidRelease:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        raise InvalidRelease("Invalid release references: " + str(error)) from error


def healthy(revision: str) -> bool:
    import urllib.request

    url = os.environ["EVENT_HEALTH_URL"]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(30):
        try:
            with opener.open(url, timeout=2) as response:
                result = json.load(response)
                if isinstance(result, dict) and result.get("revision") == revision:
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
            validate_release(release, manifest["modules"])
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
            validate_release(stage, manifest["modules"])
            shutil.copyfile(manifest_file, stage / "manifest.json")
            if release.exists() or release.is_symlink():
                remove_release(release)
            link_history(stage, active, previous)
            stage.rename(release)

        monitor = os.environ.get("EVENT_HEALTH_URL")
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
