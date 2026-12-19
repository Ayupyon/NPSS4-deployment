"""Build small, ordinary-image catalog releases for watcher integration tests."""

import base64
import contextlib
import hashlib
import json
import sqlite3
import struct
import zipfile
import zlib
from pathlib import Path

import item_bundle_fixtures

EVENT_ID = "a" * 32
CUSTOM_ID = 1000001
CUSTOM_ASSET = f"assets/image/units/custom/{CUSTOM_ID}/main.png"


def encoded(value: object) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded(value))


def record(path: Path) -> dict:
    content = path.read_bytes()
    return {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}


def archive(path: Path, files: dict[str, Path]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as output:
        for name, source in sorted(files.items()):
            output.write(source, name)


def png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, content: bytes) -> bytes:
        return struct.pack(">I", len(content)) + kind + content + struct.pack(">I", zlib.crc32(kind + content))

    raw = (b"\0" + b"\x20\x50\x80" * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def make_units(directory: Path) -> None:
    directory.mkdir(parents=True)
    database_path = directory / "unit.db_"
    rows = [
        (50, 100, 101, 110, 111, "assets/image/normal.png", "assets/image/rank.png"),
        (CUSTOM_ID, 1000001, 1000002, 1000001, 1000002, CUSTOM_ASSET, CUSTOM_ASSET),
    ]
    columns = (
        "unit_id", "normal_card_id", "rank_max_card_id", "normal_unit_navi_asset_id",
        "rank_max_unit_navi_asset_id", "normal_icon_asset", "rank_max_icon_asset",
    )
    with contextlib.closing(sqlite3.connect(database_path)) as database, database:
        database.executescript((Path(__file__).parent / "fixtures/unit-schema.sql").read_text())
        def insert(table: str, overrides: dict) -> None:
            fields = database.execute(f'PRAGMA table_info("{table}")').fetchall()
            values = [overrides.get(name, "" if "TEXT" in kind else 0) for _, name, kind, *_ in fields]
            database.execute(f'INSERT INTO "{table}" VALUES ({",".join("?" for _ in fields)})', values)

        for row in rows:
            insert("unit_m", dict(zip(columns, row)))
        for curve in (1, 3):
            insert("unit_level_limit_m", {"unit_level_limit_id": curve})
            for level in range(100, 501):
                insert("unit_level_limit_pattern_m", {"unit_level_limit_id": curve, "unit_level": level})
        database.row_factory = sqlite3.Row
        native_rows = {row["unit_id"]: dict(row) for row in database.execute("SELECT * FROM unit_m")}
    with contextlib.closing(sqlite3.connect(directory / "unit_catalog.sqlite")) as catalog, catalog:
        catalog.executescript("""
            CREATE TABLE units (unit_id INTEGER PRIMARY KEY, unit_number INTEGER, rarity TEXT, color TEXT,
                kind INTEGER, unit_type_id INTEGER, name TEXT, title TEXT, skill_id INTEGER, leader_type INTEGER,
                is_custom INTEGER, unit_level_limit_id INTEGER, search_text TEXT, card_json TEXT,
                override_json TEXT, native_json TEXT);
            CREATE INDEX units_number ON units(unit_number, unit_id);
            CREATE INDEX units_facets ON units(rarity, color, kind, unit_id);
            CREATE INDEX units_person ON units(unit_type_id, unit_id);
            CREATE INDEX units_name ON units(name, unit_id);
            CREATE TABLE unit_limit_curves (unit_id INTEGER PRIMARY KEY, unit_level_limit_id INTEGER);
            CREATE INDEX unit_limit_curves_id ON unit_limit_curves(unit_level_limit_id);
            CREATE TABLE unit_tags (unit_id INTEGER, tag_id INTEGER);
            CREATE INDEX unit_tags_tag ON unit_tags(tag_id, unit_id);
            CREATE TABLE unit_albums (unit_id INTEGER, album_id INTEGER);
            CREATE INDEX unit_albums_album ON unit_albums(album_id, unit_id);
            CREATE TABLE catalog_documents (name TEXT PRIMARY KEY, document_json TEXT);
        """)
        names = ("aliases", "centers", "custom-rules", "editor-rules", "en", "growth", "limitGrowth", "people", "relationships", "series", "skillLevels", "tags", "zh")
        documents = {name: {} for name in names}
        documents["tags"] = {"1": "fixture tag"}
        documents["series"] = {"2": ["fixture album"]}
        catalog.executemany("INSERT INTO catalog_documents VALUES (?,?)", [(name, json.dumps(value)) for name, value in documents.items()])
        for index, row in enumerate(rows):
            override = {} if not index else {"art": {"main": "fixture"}}
            card = {
                "id": row[0], "no": row[0], "rarity": "UR", "color": "Smile", "kind": 1, "who": 1,
                "name": "fixture", "title": "fixture", "sid": 0, "lead": 0,
                "tag": [1] if not index else [], "album": [2] if not index else [],
            }
            catalog.execute(
                "INSERT INTO units VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row[0], card["no"], card["rarity"], card["color"], card["kind"], card["who"], card["name"],
                    card["title"], card["sid"], card["lead"], index, (1, 3)[index], "fixture", json.dumps(card),
                    json.dumps(override), json.dumps(native_rows[row[0]]),
                ),
            )
        catalog.executemany("INSERT INTO unit_limit_curves VALUES (?,?)", [(50, 1), (CUSTOM_ID, 3)])
        catalog.execute("INSERT INTO unit_tags VALUES (50, 1)")
        catalog.execute("INSERT INTO unit_albums VALUES (50, 2)")
    write_json(directory / "catalog_meta.json", {
        "schema_version": 1, "base_client_version": "59.4", "revision": "fixture",
        "built_at": "2026-12-19T00:00:00Z", "unit_level_limit_ids": {"50": 1, str(CUSTOM_ID): 3},
    })
    cards = [
        {"unit_id": CUSTOM_ID, "rank": rank, "card_id": rows[1][rank], "unit_navi_asset_id": rows[1][rank + 2], "asset": CUSTOM_ASSET}
        for rank in (1, 2)
    ]
    write_json(directory / "custom_card_art.json", {"schema_version": 1, "base_client_version": "59.4", "cards": cards})
    image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAQAAAACCAIAAADwyuo0AAAAC0lEQVR4nGNgwAUAABoAAbw84EEAAAAASUVORK5CYII=")
    digest = hashlib.sha256(image).hexdigest()
    image_path = directory / f"assets/{digest}.png"
    image_path.parent.mkdir()
    image_path.write_bytes(image)
    assets = {CUSTOM_ASSET: {"path": f"assets/{digest}.png", "size": len(image), "md5": hashlib.md5(image).hexdigest(), "sha256": digest}}
    write_json(directory / "assets_manifest.json", {"assets": assets})
    update = directory / "client/update"
    archive(update / f"unit_assets_{hashlib.sha256(encoded(assets)).hexdigest()[:8]}.zip", {CUSTOM_ASSET: image_path})
    temporary = update / "unit_db.zip"
    archive(temporary, {"db/unit/unit.db_": database_path, "db/unit/custom_card_art.json": directory / "custom_card_art.json"})
    temporary.rename(update / f"unit_db_{record(temporary)['sha256'][:8]}.zip")


def make_events(directory: Path) -> None:
    directory.mkdir(parents=True)
    assets = {
        role: {"path": f"events/definitions/{EVENT_ID}/assets/{role}.png", "sha256": "a" * 64, "size": 100, "width": 1380, "height": 640}
        for role in ("banner", "background")
    }
    summary = {"k": 0, "focus": [50], "additional": {"a1": CUSTOM_ID}, "prize_bindings": {"0": f"u{CUSTOM_ID}"}, "art": [assets[role]["path"] for role in ("banner", "background")]}
    with contextlib.closing(sqlite3.connect(directory / "event_catalog.sqlite")) as database, database:
        database.executescript("""
            CREATE TABLE catalog_meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE events (event_id TEXT PRIMARY KEY, k INTEGER, asset_hashes TEXT, summary_json TEXT, state TEXT, published_event_id INTEGER, published_revision INTEGER, published_saved_revision INTEGER, publication_json TEXT);
            CREATE TABLE event_details (event_id TEXT PRIMARY KEY REFERENCES events(event_id), songs_json TEXT, rewards_json TEXT, rules_json TEXT, preset_json TEXT, event_json TEXT);
            CREATE TABLE event_assets (event_id TEXT REFERENCES events(event_id), role TEXT, path TEXT, sha256 TEXT, size INTEGER, width INTEGER, height INTEGER, PRIMARY KEY(event_id, role));
            CREATE TABLE templates (template_json TEXT, builtin_json TEXT);
            CREATE TABLE presets (preset_json TEXT);
            CREATE TABLE reward_references (reference_json TEXT);
        """)
        database.executemany("INSERT INTO catalog_meta VALUES (?,?)", [("schema_version", "1"), ("base_client_version", "59.4")])
        database.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)", (EVENT_ID, 0, json.dumps(assets), json.dumps(summary), "unpublished", None, None, None, None))
        database.execute("INSERT INTO event_details VALUES (?,?,?,?,?,?)", (EVENT_ID, "[1]", json.dumps([[0, "100", "0", "u50", "1"], [0, "200", "0", "general:3", "1"]]), "{}", "null", json.dumps(summary)))
        database.executemany("INSERT INTO event_assets VALUES (?,?,?,?,?,?,?)", [(EVENT_ID, role, asset["path"], asset["sha256"], asset["size"], asset["width"], asset["height"]) for role, asset in assets.items()])
    write_json(directory / "schedule.json", {"schema_version": 1, "events": []})
    write_json(directory / "installed.json", {"schema_version": 1, "entries": {}})
    for name in ("event_home", "event_presentation", "score_match_presentation"):
        write_json(directory / f"{name}.json", {})


def make_previews(directory: Path) -> None:
    image = directory / "images/scene.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(png(1380, 640))
    entry = {"file": "images/scene.png", "content_type": "image/png", "width": 1380, "height": 640, **record(image)}
    paths = [CUSTOM_ASSET, *(f"events/definitions/{EVENT_ID}/assets/{role}.png" for role in ("banner", "background"))]
    write_json(directory / "module.json", {"schema_version": 1, "module": "previews", "base_client_version": "59.4"})
    write_json(directory / "manifest.json", {"schema_version": 1, "items": {path: entry for path in paths}})


def publish_event(directory: Path) -> None:
    """Add an independently pinned runtime snapshot for the saved event."""
    snapshot = directory / "definitions" / EVENT_ID
    write_json(snapshot / "runtime.json", {"event_id": 103, "instance_key": EVENT_ID, "rule_preset": "rules.json"})
    write_json(snapshot / "rules.json", {"points": [1]})
    for role in ("banner", "background"):
        image = snapshot / f"assets/{role}.png"
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(png(1380, 640))
    hashes = {name: record(snapshot / name)["sha256"] for name in ("rules.json", "assets/banner.png", "assets/background.png")}
    item = {"state": "published", "event_id": 103, "kind": "marathon", "revision": 2, "saved_revision": 1, "hashes": hashes}
    package_path = f"event-home/releases/{EVENT_ID}/package.zip"
    package = directory / "client" / package_path
    archive(package, {"banner.png": snapshot / "assets/banner.png"})
    binding = {"zip_path": package_path, "zip_sha256": record(package)["sha256"]}
    write_json(directory / "installed.json", {"schema_version": 1, "entries": {EVENT_ID: item}})
    write_json(directory / "schedule.json", {"schema_version": 1, "events": [{"path": f"definitions/{EVENT_ID}/runtime.json", "event_type": "marathon", "download": binding}]})
    with contextlib.closing(sqlite3.connect(directory / "event_catalog.sqlite")) as database, database:
        database.execute(
            "UPDATE events SET state=?, published_event_id=?, published_revision=?, published_saved_revision=?, publication_json=?",
            (item["state"], item["event_id"], item["revision"], item["saved_revision"], json.dumps(item)),
        )


def make_sources(directory: Path) -> None:
    make_units(directory / "units")
    make_events(directory / "events")
    make_previews(directory / "previews")
    item_bundle_fixtures.create_bundle(directory / "items")
    (directory / "songs").mkdir()
    with contextlib.closing(sqlite3.connect(directory / "songs/live.db_")) as database, database:
        database.execute("CREATE TABLE live_track_m (live_track_id INTEGER PRIMARY KEY)")
        database.execute("CREATE TABLE live_setting_m (live_setting_id INTEGER PRIMARY KEY)")
        database.execute("INSERT INTO live_track_m VALUES (1)")
        database.execute("INSERT INTO live_setting_m VALUES (10)")

